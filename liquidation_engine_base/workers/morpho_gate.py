"""
Morpho trigger gate (Phase C / C7, 2026-07-20) — seam 3 of MorphoAdapter.

Structurally mirrors workers/compound_gate.py (Invariant #7 — the engine must not tell the
protocols apart), but the TRIGGER is the PER-MARKET oracle, not the shared Chainlink the
engine streams (plan §3.1). Reuses the protocol-agnostic hot-path primitives verbatim
(try_claim, operator_pool nonce isolation, _fire_async_coro multi-path broadcast, kill-switch,
receipt cooldowns) — only the price source and the target contract OP differ from Aave.

Trigger doctrine (plan §4):
  Morpho has no ws_lead/sequencer-lead and no isLiquidatable() view. The real-time signal is
  the in-memory compute_live_hf_morpho priced in the engine's Chainlink USD basis (exact when
  the market oracle tracks Chainlink — the common WETH/WBTC/wstETH case). Two fire paths:
    (1) ORACLE  — live HF < HF_EXEC_THRESHOLD (0.9997, stricter under a stale liq_price)
    (2) SWEEPER — fresh on-chain HF<1 from the refresh worker (pos.onchain_hf, S4), with a
                  live-HF sanity check so a recovered price can't fire a stale flag.
  The AUTHORITY is the on-chain confirm (§3.4): re-read position+market+oracle.price() via
  Multicall3, recompute HF<1, fail-CLOSED on any error (no NotLiquidatable revert can slip
  through). Signs with this protocol's DEDICATED operator wallet, to its FlashLiquidatorProtocol
  v4 at config.MORPHO_CONTRACT_ADDRESS (0x204Ff7DB…, Base mainnet, deployed + bytecode-verified
  2026-08-14) — OP=8 for a Uniswap V3 route, OP=11 when the adapter picks Aerodrome SlipStream.
  Real fire from here on is gated only by config.SNIPER_DRY_RUN, not by any contract blocker.
"""

from __future__ import annotations

import asyncio
import threading
import time

import config
from cache import morpho_oracle_cache as _moc
from cache import morpho_record_cache as _mrec
from cache import operator_pool as _op_pool
from cache.execution_state import clear_execution, is_executing, try_claim
from cache.position_cache import safe_age
from cache.price_cache import get_oracle_price as _get_oracle_price, get_price as _get_price
from config import CHAIN_ID, GAS_MULTIPLIER_ATTACK
from core.execution_paths import EXEC_PATH_PROTOCOL_MORPHO
from core.gates.safety_floor import SafetyGateFloor as _SafetyGateFloor
from services.morpho_positions_fetcher import compute_live_hf_morpho
from services.receipt_collector import get_cooldowns as _get_cooldowns
from workers import morpho_armed as _armed_q
from workers.sniper_broadcast import _fire_async_coro
from services import confirm_verdict as _cv

# Sweeper fast-path: how old the refresh worker's on-chain HF<1 may be (HOT tier ~30s).
_SWEEPER_MAX_AGE_SEC = float(getattr(config, "MORPHO_SWEEPER_MAX_AGE_SEC", 35.0))
# Precomputed calldata is reused if younger than this, else rebuilt at fire.
_PRECALLDATA_MAX_AGE_SEC = float(getattr(config, "MORPHO_PRECALLDATA_MAX_AGE_SEC", 30.0))
# Fire only when HF < this (0.03% buffer, mirrors Aave/Compound — never flat < 1.0).
_HF_EXEC_THRESHOLD = float(getattr(config, "MORPHO_HF_EXECUTION_THRESHOLD", 0.9997))
# Authoritative on-chain confirm immediately before firing (fail-CLOSED, plan §3.4).
_ONCHAIN_CONFIRM = bool(getattr(config, "MORPHO_ONCHAIN_CONFIRM", True))
_CONFIRM_TIMEOUT_S = float(getattr(config, "MORPHO_CONFIRM_TIMEOUT_MS", 250.0)) / 1000.0
# B1: старая запись не блокирует в полу, а отдаёт решение confirm'у (только если он включён).
_STALE_DEFERS = bool(getattr(config, "MORPHO_STALE_DEFERS_TO_CONFIRM", False))
_STALE_LOG_EVERY_SEC = 60.0
_stale_logged: dict[str, float] = {}     # borrower → когда печатали «confirm decides»
_GAS_MORPHO = int(getattr(config, "MORPHO_GAS_LIMIT", 800_000))

# Dedicated confirm fetchers: FAST low-latency endpoints with a tight timeout — NOT the ~1s
# isolated cold pool, which would stall the fire. skip_throttle: no slot wait.
#
# C2 (fixplan 2026-08-14): the confirm is the AUTHORITY and it is fail-CLOSED — a 429 or a
# timeout means we do NOT fire while the competitor does. Standing that gate on the free
# public base.org endpoint (already observed 429ing, VIRGINIA.md §3) made our fire rate a
# function of someone else's rate limit. Order now: PAID Alchemy (RPC_RECEIPT) first, then
# the free endpoints as an explicit fallback chain. Fallback advances ONLY on an
# undecidable answer (None = RPC error/timeout); a decided verdict (True/False) is
# authoritative and ends the chain immediately — a "healthy" verdict must never be retried
# on another node until some node says otherwise.
_CONFIRM_MAX_ENDPOINTS = int(getattr(config, "MORPHO_CONFIRM_MAX_ENDPOINTS", 2))
# F1 (пролив 30/31.08): голова цепочки — Flashblocks-preconf на теге "pending".
_CONFIRM_PRECONF = bool(getattr(config, "MORPHO_CONFIRM_PRECONF", True))
_CONFIRM_PRECONF_TIMEOUT_S = float(
    getattr(config, "MORPHO_CONFIRM_PRECONF_TIMEOUT_MS", 150.0)) / 1000.0
_CONFIRM_PRECONF_RATIO = bool(getattr(config, "MORPHO_CONFIRM_PRECONF_RATIO", True))
# BR19b: F1-b только по «безопасным» ногам (разлок во флешблоке; не-SVR фид) при выключенном
# общем флаге. Откат — MORPHO_RATIO_SAFE_LEGS=0.
_RATIO_SAFE_LEGS = bool(getattr(config, "MORPHO_RATIO_SAFE_LEGS", True))
_confirm_fetchers: list = []
# Телеметрия F1: сколько вердиктов вынес каждый источник (виден в heartbeat/логе).
_confirm_src_stats: dict = {}

# ── G2 (пролив 2026-09-02): свой пул потоков под confirm ──────────────────────────
# `asyncio.to_thread` исполняется в ДЕФОЛТНОМ executor'е loop'а — min(32, cpu+4) = 6 на
# двух vCPU Virginia, при MORPHO_PARALLEL_CANDIDATES=8 и общем использовании с
# sniper_gates. Каскад кандидатов вставал в очередь по 6 слотов × (150 мс preconf +
# 250 мс Alchemy) — измеренные 2.6 с пути до отправки. Работа I/O-bound, GIL свободен.
_CONFIRM_POOL_WORKERS = max(1, int(getattr(config, "MORPHO_CONFIRM_POOL_WORKERS", 16)))
# BR17d (каскад 08.10, confirm p50 648 / p90 1091 мс): звенья confirm шли строго по очереди —
# таймаут 250 мс, второе звено, при «устарел» сон 150 мс и второй проход. Хедж: если звено
# молчит дольше N мс, параллельно стартует следующее. 0 = как было (последовательно).
_CONFIRM_HEDGE_S = max(0.0, float(getattr(config, "MORPHO_CONFIRM_HEDGE_MS", 60.0))) / 1000.0
_confirm_pool = None
_confirm_pool_lock = threading.Lock()
# DL (пролив 15.10 02:22:54, снайпер Morpho молчал 2.5 ч до рестарта): _confirm_sync сам
# исполняется в _confirm_pool, а хедж клал внутренние _ask_confirm в ТОТ ЖЕ пул и ждал последнее
# звено без таймаута. Каскад занял все 16 потоков внешними проверками — их внутренние запросы
# встали в очередь за ними же (py-spy: 40 потоков в _pass_hedged → wait). Внутренние запросы —
# в свой пул: его задачи ничего не ждут, цикла нет. Плюс предел ожидания: нет решения за срок →
# fail-closed (как сбой RPC — следующий тик). Отставшие запросы дорабатывают в пуле.
_HEDGE_POOL_WORKERS = max(1, int(getattr(config, "MORPHO_CONFIRM_HEDGE_POOL_WORKERS", 48)))
_HEDGE_DEADLINE_S = max(0.1, float(getattr(config, "MORPHO_CONFIRM_HEDGE_DEADLINE_MS", 3000.0)) / 1000.0)
_hedge_pool = None


def _get_confirm_pool():
    """Ленивый синглтон: пул не должен создаваться при импорте (тесты, скрипты)."""
    global _confirm_pool
    if _confirm_pool is not None:
        return _confirm_pool
    with _confirm_pool_lock:
        if _confirm_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _confirm_pool = ThreadPoolExecutor(
                max_workers=_CONFIRM_POOL_WORKERS,
                thread_name_prefix="morpho_confirm")
    return _confirm_pool


def _get_hedge_pool():
    """DL: пул внутренних запросов хеджа — отдельно от _confirm_pool, где исполняются сами проверки."""
    global _hedge_pool
    if _hedge_pool is not None:
        return _hedge_pool
    with _confirm_pool_lock:
        if _hedge_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _hedge_pool = ThreadPoolExecutor(
                max_workers=_HEDGE_POOL_WORKERS,
                thread_name_prefix="morpho_hedge")
    return _hedge_pool


def _pool_responsive(pool, timeout: float) -> bool:
    """Пустая задача исполнилась за timeout — пул не заклинен."""
    try:
        pool.submit(lambda: None).result(timeout=timeout)
        return True
    except Exception:
        return False


def confirm_pool_watchdog() -> None:
    """DL: сторож пулов confirm/хеджа (main.start_workers). Пустая задача не исполнилась за
    MORPHO_CONFIRM_WATCHDOG_ALERT_SEC → строка + TG; за MORPHO_CONFIRM_WATCHDOG_EXIT_SEC →
    выход процесса (systemd Restart=on-failure поднимет). Снайпер без confirm слеп, а процесс
    жив и молчит — 15.10 так прошёл весь пролив. EXIT_SEC=0 — только алерт."""
    import os
    from core.kill_switch import KILL_EVENT
    alert_s = max(1.0, float(getattr(config, "MORPHO_CONFIRM_WATCHDOG_ALERT_SEC", 30.0)))
    exit_s = max(0.0, float(getattr(config, "MORPHO_CONFIRM_WATCHDOG_EXIT_SEC", 120.0)))
    period = max(1.0, float(getattr(config, "MORPHO_CONFIRM_WATCHDOG_PERIOD_SEC", 10.0)))

    def _tg(text: str) -> None:
        try:
            from tg import notifier as _tg_n
            _tg_n.send_direct(text)
        except Exception:
            pass

    stuck_since: dict = {}                         # пул → monotonic начала молчания
    while not KILL_EVENT.wait(period):
        for name, pool in (("confirm", _confirm_pool), ("hedge", _hedge_pool)):
            if pool is None:
                continue
            if _pool_responsive(pool, alert_s):
                if stuck_since.pop(name, None) is not None:
                    print(f"[CONFIRM_WATCHDOG] 🟢 пул {name} снова исполняет задачи", flush=True)
                    _tg(f"🟢 <b>CONFIRM POOL</b> — пул <code>{name}</code> ожил")
                continue
            now = time.monotonic()
            if name not in stuck_since:
                stuck_since[name] = now - alert_s
                print(f"[CONFIRM_WATCHDOG] 🔴 пул {name} не исполнил пустую задачу за {alert_s:.0f} с — "
                      f"снайпер Morpho слеп", flush=True)
                _tg(f"🔴 <b>CONFIRM POOL STUCK</b> — пул <code>{name}</code> молчит {alert_s:.0f} с, "
                    f"Morpho-снайпер слеп" + (f"; рестарт после {exit_s:.0f} с молчания" if exit_s else ""))
            silent = now - stuck_since[name]
            if exit_s and silent >= exit_s:
                print(f"[CONFIRM_WATCHDOG] пул {name} молчит {silent:.0f} с → выход процесса "
                      f"(systemd поднимет)", flush=True)
                _tg(f"🔴 <b>CONFIRM POOL STUCK</b> — {silent:.0f} с, процесс перезапускается")
                time.sleep(3.0)                    # TG-очередь успевает отправить
                os._exit(1)


# Circuit-breaker на preconf-звено: N отказов подряд → выключено на _CB_COOLDOWN.
# Звено остаётся ПЕРВЫМ по приоритету, но не облагает каждого кандидата каскада своим
# таймаутом, когда публичный узел заведомо в лимите.
_CB_ERRORS = max(1, int(getattr(config, "MORPHO_CONFIRM_PRECONF_CB_ERRORS", 5)))
_CB_COOLDOWN = float(getattr(config, "MORPHO_CONFIRM_PRECONF_CB_COOLDOWN_SEC", 20.0))
_preconf_cb = {"errors": 0, "open_until": 0.0, "trips": 0}
# Round-robin по preconf-головам цепочки confirm (G1). Список в одну ячейку, а не int,
# чтобы не тащить `global` в горячую функцию.
_preconf_rr = [0]
# То же для НЕ-preconf звеньев: по скольким узлам разводить каскад (2026-09-04).
# Бенч с сервера: p50 10–30 мс поодиночке, но всплеск ×8 в ОДИН узел = max 341–443 мс
# при таймауте 250 мс. Очередь создавали мы сами.
_CONFIRM_SPREAD_N = max(1, int(getattr(config, "MORPHO_CONFIRM_SPREAD_N", 4)))
_rest_rr = [0]
# BR15c: имена звеньев из MORPHO_CONFIRM_RESERVED_URLS — всегда первыми, вне круговой раскладки.
_reserved_names: set = set()
# BR15c (шаг 5): счётчик запросов к выделенному узлу за сутки UTC и потолок (П4).
_resv_lock = threading.Lock()
_resv_day = {"day": "", "req": 0, "capped": False}


def _resv_take() -> bool:
    """Учесть один запрос к выделенному узлу. False — потолок суток исчерпан, узел не спрашивать."""
    cap = int(getattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 0) or 0)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    alert = False
    with _resv_lock:
        if _resv_day["day"] != day:
            _resv_day.update(day=day, req=0, capped=False)
        if cap > 0 and _resv_day["req"] >= cap:
            if not _resv_day["capped"]:
                _resv_day["capped"] = alert = True
            ok = False
        else:
            _resv_day["req"] += 1
            ok = True
    if alert:
        print(f"[CONFIRM_RESERVED] cap reached req_today={cap}/{cap} — узел выключен до 00:00 UTC")
        try:
            from tg import notifier as _tg
            _tg.send_direct(f"🔴 [le-base] выделенный узел confirm: потолок {cap} запросов/сутки исчерпан — "
                            f"до 00:00 UTC confirm идёт по бесплатным (MORPHO_CONFIRM_RESERVED_DAILY_CAP)")
        except Exception:
            pass
    return ok


_resv_last_use = [0.0]


def _resv_keepalive_tick(fetchers: list, every: float) -> int:
    """BR15c-cold: один такт — тронуть выделенные узлы, которых не спрашивали `every` с. → сколько тронуто."""
    if time.time() - _resv_last_use[0] < every:
        return 0
    n = 0
    for name, f, _tag in fetchers:
        if name in _reserved_names and _resv_take():
            n += 1
            try:
                f.w3.eth.block_number
            except Exception as e:
                print(f"[CONFIRM_RESERVED] keepalive err {name}: {type(e).__name__}: {str(e)[:80]}")
    _resv_last_use[0] = time.time()
    return n


def _resv_keepalive_loop(every: float) -> None:
    fetchers = _get_confirm_fetchers()            # цепочка — при старте, не на первом confirm
    print(f"[CONFIRM_RESERVED] keepalive every={every:.0f}s names={sorted(_reserved_names)}")
    while True:
        time.sleep(max(5.0, every / 3))
        try:
            _resv_keepalive_tick(fetchers, every)
        except Exception:
            pass


def start_reserved_keepalive() -> bool:
    every = float(getattr(config, "MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC", 0) or 0)
    if every <= 0 or not getattr(config, "MORPHO_CONFIRM_RESERVED_URLS", ""):
        return False
    threading.Thread(target=_resv_keepalive_loop, args=(every,), daemon=True,
                     name="confirm-resv-keepalive").start()
    return True


def _resv_capped() -> bool:
    with _resv_lock:
        return _resv_day["capped"] and _resv_day["day"] == time.strftime("%Y-%m-%d", time.gmtime())


def take_reserved_w3():
    """MW-ANKR (23.10): Web3 выделенного узла confirm для чужого горячего вызова (предпроверка Moonwell
    reactive) — тот же тёплый сокет и тот же суточный потолок. None — узла нет / потолок суток."""
    for name, fetcher, tag in _get_confirm_fetchers():
        if name in _reserved_names and tag is None:
            if not _resv_take():
                return None
            _resv_last_use[0] = time.time()
            return fetcher.w3
    return None


def get_reserved_stats() -> dict:
    """BR15c: для heartbeat — `[CONFIRM_RESERVED] req_today/cap`."""
    with _resv_lock:
        return {"names": sorted(_reserved_names), "req_today": _resv_day["req"],
                "cap": int(getattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 0) or 0),
                "capped": _resv_day["capped"]}


def _preconf_cb_open() -> bool:
    return time.time() < _preconf_cb["open_until"]


def _preconf_cb_note(ok: bool) -> None:
    if ok:
        _preconf_cb["errors"] = 0
        _preconf_cb["open_until"] = 0.0
        return
    _preconf_cb["errors"] += 1
    if _preconf_cb["errors"] >= _CB_ERRORS:
        _preconf_cb["open_until"] = time.time() + _CB_COOLDOWN
        _preconf_cb["errors"] = 0
        _preconf_cb["trips"] += 1
        print(f"[MORPHO_GATE] preconf confirm-звено выключено на {_CB_COOLDOWN:.0f}s "
              f"({_CB_ERRORS} отказов подряд; trip #{_preconf_cb['trips']})")


def get_confirm_breaker_stats() -> dict:
    """Состояние circuit-breaker'а preconf-звена (heartbeat)."""
    return {"trips": _preconf_cb["trips"],
            "open": _preconf_cb_open(),
            "open_left_sec": round(max(0.0, _preconf_cb["open_until"] - time.time()), 1)}


def _parse_confirm_override(raw: str, host_quarantine: bool = True) -> list:
    """F5: `MORPHO_CONFIRM_RPC_URLS` → [(name, url)]. Формат "name=url,..." или "url,...".
    Пустая/битая строка → [] (дефолтная цепочка ниже).
    BR15c: host_quarantine=False — только точный _DEAD_RPC_URLS (резервный узел на хосте из карантина)."""
    out: list = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, _, url = chunk.partition("=")
        if not url:
            name, url = "confirm", chunk
        url = url.strip()
        _dead = (config._is_dead_rpc(url) if host_quarantine else
                 url.rstrip("/") in {u.rstrip("/") for u in config._DEAD_RPC_URLS})
        if url.startswith("http") and not _dead:   # R3: карантин по хосту
            out.append((name.strip() or "confirm", url))
    return out


def _get_confirm_fetchers() -> list:
    """Ordered [(name, fetcher, block_tag)] confirm chain, built once.

    F1: первым идёт Flashblocks-preconf с block_tag="pending". Его `pending` — текущий
    строящийся блок, т.е. состояние УЖЕ после приземлившегося transmit'а Chainlink; все
    остальные звенья читают `latest` и по построению отстают ровно на ту цену, ради форы
    на которой существует preconf-фид. Порядок именно такой, а не «платный первым»: вердикт
    должен выноситься на состоянии, против которого наша транзакция и будет исполняться."""
    global _confirm_fetchers
    if _confirm_fetchers:
        return _confirm_fetchers
    from web3 import Web3
    from services.morpho_positions_fetcher import MorphoPositionsFetcher
    # 2026-08-28: ярлык "Lava" здесь врал ещё до того, как Lava умерла — под ним стоит
    # RPC_WARM, чья роль менялась (llamarpc → Lava → Tenderly). Имена теперь совпадают с
    # тем, что реально в конфиге, и цепочка длиннее: confirm fail-CLOSED, и каждый
    # отвалившийся эндпоинт — это НЕсделанный файр при живом конкуренте.
    candidates: list = []
    # G1/F5 (пролив 2026-09-02): preconf-голова цепочки была ОДНИМ URL — тем самым,
    # который 02.09 отдал ReadTimeout ровно в секунду transmit'а, и вместе с ним
    # confirm терял preconf-состояние целиком. Замер 2026-09-03 показал, что pending-вид
    # отдают три бесплатных узла (см. config.RPC_FLASHBLOCKS_PRECONF_URLS); берём все
    # как РАВНОПРАВНЫЕ головы. Пробуется на каждый confirm ровно ОДНА из них (см.
    # _confirm_sync), поэтому бюджет времени не растёт — растёт только живучесть.
    if _CONFIRM_PRECONF:
        _pre_urls = list(getattr(config, "RPC_FLASHBLOCKS_PRECONF_URLS", ()) or ())
        _primary = getattr(config, "RPC_FLASHBLOCKS_PRECONF", "")
        if _primary and _primary not in _pre_urls:
            _pre_urls.insert(0, _primary)
        # Имя первой головы остаётся "preconf" — под этим ключом копится телеметрия
        # F1 (`confirm_src` в heartbeat), и переименовывать её значило бы обнулить ряд.
        for _i, _u in enumerate(_pre_urls):
            candidates.append(("preconf" if _i == 0 else f"preconf{_i + 1}", _u, "pending"))
    # BR15c: выделенный узел — до всех бесплатных; в _confirm_sync всегда первым, вне раскладки.
    for _n, _u in _parse_confirm_override(getattr(config, "MORPHO_CONFIRM_RESERVED_URLS", ""),
                                          host_quarantine=False):
        candidates.append((_n, _u, None))
        _reserved_names.add(_n)
    # F5: выделенный (в идеале платный, не общий с рефрешем) контур под confirm.
    for _n, _u in _parse_confirm_override(getattr(config, "MORPHO_CONFIRM_RPC_URLS", "")):
        candidates.append((_n, _u, None))
    # 🔴 ПЕРЕСОБРАН 2026-09-04. Alchemy стоял вторым звеном как «PAID … первым» — но у
    # ключа ИСЧЕРПАНА МЕСЯЧНАЯ КВОТА: одиночный запрос с сервера отдаёт
    # `429 Monthly capacity limit exceeded`, и в бенче confirm-нагрузки он дал 0/12.
    # При `_CONFIRM_MAX_ENDPOINTS = 2` это означало, что авторитетная, FAIL-CLOSED
    # цепочка состояла из preconf + ЗАВЕДОМО МЁРТВОГО узла: стоило preconf'у ответить
    # «не могу судить» — и файр не происходил вообще. Ровно тот отказ, который дороже
    # всего (пропущенный шанс при живом конкуренте).
    #
    # Порядок ниже — по бенчу С VIRGINIA 2026-09-04 на РЕАЛЬНОМ payload'е confirm'а
    # (Multicall3 aggregate3: market + position + idToMarketParams), 12 последовательных
    # вызовов + всплеск на 8 параллельных = размер MORPHO_PARALLEL_CANDIDATES:
    #     Chainstack  p50  10ms  p95  15ms  посл. 12/12  всплеск 8/8 (max 341ms)
    #     publicnode  p50  16ms  p95  22ms  посл. 12/12  всплеск 8/8 (max 378ms)
    #     blastapi    p50  22ms  p95  28ms  посл. 12/12  всплеск 8/8 (max 386ms)
    #     BlockPI     p50  30ms  p95  84ms  посл. 12/12  всплеск 8/8
    #     Ankr        p50  16ms  p95  77ms  посл. 12/12  всплеск 8/8
    #     base.org / Tenderly — 429 под этой нагрузкой: их уже едят cold- и
    #                           oracle-пулы, ставить сюда высоко нельзя
    #     Alchemy 0/12 (429 квота) · dRPC 408 · GetBlock 402 · AllThatNode 429
    # Свободные оказались БЫСТРЕЕ платного в 1.6–2.5 раза даже когда тот был жив.
    # Alchemy не удалён, а задвинут в хвост: квота месячная, обновится — ротация
    # подхватит его сама, без правки кода.
    candidates += [
        ("Chainstack", getattr(config, "RPC_CHAINSTACK", ""), None),
        ("publicnode", getattr(config, "RPC_PUBLICNODE", ""), None),
        ("blastapi",   getattr(config, "RPC_BLASTAPI", ""), None),
        ("BlockPI",    getattr(config, "RPC_BLOCKPI", ""), None),
        ("Ankr",       getattr(config, "RPC_ANKR", ""), None),
        ("base.org",   getattr(config, "RPC_NATIVE", ""), None),
        ("Tenderly",   getattr(config, "RPC_TENDERLY", ""), None),
        # R4 (27.09): Alchemy убран совсем — не используем.
        ("dRPC",       getattr(config, "RPC_DRPC", ""), None),
    ]
    seen: set = set()
    out: list = []
    for name, url, tag in candidates:
        if not isinstance(url, str) or not url or (url, tag) in seen:
            continue
        seen.add((url, tag))
        _kwargs = {"timeout": (_CONFIRM_PRECONF_TIMEOUT_S if tag == "pending"
                               else _CONFIRM_TIMEOUT_S)}
        if "preconf" in url or tag == "pending":
            # Cloudflare 403'ит запросы без браузерного User-Agent — та же гоча, что уже
            # записана для flashblocks_feed ([[feedback-web3py-hex-and-cloudflare-gotchas]]).
            _kwargs["headers"] = {"Content-Type": "application/json",
                                  "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
        # BR2b (F9): фабрика — без повторов web3 под WEB3_NO_RETRY (429 узла → сразу следующий).
        from services.web3_factory import make_w3 as _make_w3_f
        w3 = _make_w3_f(url, request_kwargs=_kwargs)
        out.append((name, MorphoPositionsFetcher(w3, skip_throttle=True), tag))
    _confirm_fetchers = out
    if out:
        print(f"[MORPHO_GATE] confirm chain: "
              f"{' → '.join(n + ('@pending' if t else '') for n, _, t in out)} "
              f"(timeout {_CONFIRM_TIMEOUT_S * 1000:.0f}ms, first {_CONFIRM_MAX_ENDPOINTS} tried)")
    return out


def get_confirm_source_stats() -> dict:
    """{source → count} вердиктов. Проверка F1 после деплоя: preconf должен быть > 0."""
    return dict(_confirm_src_stats)


def _svr_legs(record: dict) -> list:
    """H2-1: ноги пары, цена которых живёт за SVR DualAggregator'ом.

    На Base это ВЕСЬ USD-периметр (замер typeAndVersion() по всем CHAINLINK_FEEDS,
    2026-09-01: восемь резолвящихся фидов — все `DualAggregator 1.0.0`), но список
    берём из конфига, а не хардкодим «все»: появится не-SVR фид — гейт его пропустит."""
    _svr = getattr(config, "SVR_AFFECTED_ASSETS",
                   getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset()))
    return [s for s in (record.get("collateral_symbol"), record.get("debt_symbol"))
            if s and s in _svr]


def _svr_apply_blocked(record: dict, now: float | None = None):
    """H2-1(a): по какой ноге открыто ещё НЕ применённое apply-окно → (символ, окно).

    Возврат не-None означает: транзакция уже приземлилась в агрегатор, но оракул рынка
    отдаёт СТАРУЮ цену и будет отдавать её до `apply_ts`. Позиция в этот момент здорова
    ончейн для всех — выстрел сюда физически не может исполниться."""
    if not bool(getattr(config, "MORPHO_SVR_APPLY_GATE", True)):
        return None
    from cache.price_cache import svr_apply_pending as _pending_win
    for sym in _svr_legs(record):
        w = _pending_win(sym, now)
        if w:
            return (sym, w)
    return None


# H2-3: как долго после разлока считать, что мы можем попасть в ОДИН батч с ним.
# Батчи внутри блока Base сменяются заметно быстрее блока; берём один блок (2 с) с
# запасом — цена ошибки несимметрична (лишняя осторожность стоит позиции в очереди,
# недостаточная — всей сделки).
_UNLOCK_DEPENDENT_SEC = float(getattr(config, "MORPHO_UNLOCK_DEPENDENT_SEC", 2.5))


def _denim_on() -> bool:
    """С4d: Denim подтверждён цепью (services/base_time) — не по часам: при переносе хардфорка флешблоки
    останутся, и «зависимая» ставка с preconf-головой нужны по-прежнему."""
    from services import base_time as _bt
    return _bt.denim_on()


def _meta_tail_cap(borrower: str) -> int:
    """MT (02.11 19:34 cbHYPE round 2318): путь 4 по разлоку стрелял tip 1.77 gwei ($0.29) в цель, которую
    Atlas ликвидировал в САМОЙ транзакции разлока (адрес в её calldata). В calldata ≈ взята (бэктест 3 сут
    81/81, FP 2 — 30.10 0x4da50) → не пропуск, а хвостовая ставка. 0 — не применять."""
    if not borrower or not bool(getattr(config, "MORPHO_META_TAIL_TIP", True)):
        return 0
    try:
        from services.flashblocks_feed import in_recent_metacall
        if in_recent_metacall(borrower) is not True:
            return 0
    except Exception:
        return 0
    return int(float(getattr(config, "MORPHO_META_TAIL_TIP_GWEI", 0.15)) * 1e9)


def _tip_mode(record: dict, now: float, borrower: str = "") -> tuple:
    """H2-3: (race, tip_cap_wei, метка) — в какой гонке идёт ЭТОТ файр.

    Две принципиально разные ситуации, которые до 15.09 обслуживались одной ставкой:

    • ЗАВИСИМАЯ — цену только что разлочила ЧУЖАЯ транзакция (Atlas), и мы можем
      оказаться с ней в одном батче. Порядок внутри батча — по убыванию tip'а, значит
      ставка выше её ставки ставит нас ВПЕРЁД разлока и убивает сделку. Потолок —
      доля от её ставки; не прочитали её — берём пол.
    • ЧЕСТНАЯ (race) — цена применилась по cutoff, транзакции за этим нет вообще
      (замер 15.09: в блоке 51347154 ни одного SecondaryRoundIdUpdated). Зависимости
      нет, порядок покупается ставкой, и мягкий кап здесь только мешает."""
    _dep_ts = _dep_tip = 0
    # BR19b: разлок уже лёг во флешблок — его транзакция в блоке ДО нашей при любой ставке,
    # «встать позади» не нужно; конкурент здесь — бэкранер (13.10: 0xb0E7, tip 1.25 gwei).
    for sym in _svr_legs(record):
        _ul = _unlock_landed(sym, now)
        if _ul:
            _mt = _meta_tail_cap(borrower)
            if _mt:                       # MT: цель в calldata metacall — почти наверняка уже взята Atlas
                return (False, _mt, f"meta_tail(unlock {now - _ul[0]:.2f}s назад, цель в metacall)")
            return (True, None, f"race(unlock во флешблоке {now - _ul[0]:.2f}s назад)")
    # С4c (31.10): после Denim флешблоков нет — разлок виден только в запечатанном блоке, встать
    # впереди него нельзя; потолок 0.9× ставки Atlas только проигрывал бы бэкранерам.
    if _denim_on():
        for sym in _svr_legs(record):
            from cache.price_cache import get_svr_unlock as _unlock
            u = _unlock(sym)
            if u and now - u[0] <= _UNLOCK_DEPENDENT_SEC:
                return (True, None, f"race(Denim: unlock в блоке {now - u[0]:.2f}s назад)")
        return (True, None, "race")
    for sym in _svr_legs(record):
        from cache.price_cache import get_svr_unlock as _unlock
        u = _unlock(sym)
        if u and now - u[0] <= _UNLOCK_DEPENDENT_SEC and u[0] > _dep_ts:
            _dep_ts, _dep_tip = u[0], u[1]
    if _dep_ts:
        _frac = float(getattr(config, "GAS_TIP_DEPENDENT_FRACTION", 0.9))
        _cap = int(_dep_tip * _frac) if _dep_tip > 0 else \
            int(getattr(config, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
        return (False, max(1, _cap), f"dependent(unlock {now - _dep_ts:.2f}s назад)")
    return (True, None, "race")


def _confirm_sync(borrower: str, record: dict, *, use_reserved: bool = True) -> tuple:
    """Blocking confirm across the fallback chain. Returns (verdict, oracle_price, state, src);
    verdict None = every endpoint failed → caller fails CLOSED.

    SYNCHRONOUS ON PURPOSE — the caller runs it in a worker thread (asyncio.to_thread).
    Previously this ran inline inside the async gate, so a cascade of N candidates blocked
    the whole event loop for N × timeout (C2).

    ── H2-1(b), разбор 2026-09-15 ────────────────────────────────────────────────
    На SVR-паре вердикт «ликвидируема», пришедший с тега `pending`, САМ ПО СЕБЕ не
    авторитетен: цепочка возвращается по первому решённому вердикту, и одного
    оптимистичного узла достаточно на файр. 15.09 в 14:47:21-24 по `0x2289A5C8` шесть
    эндпоинтов из семи сказали «здорова» (hf_onchain=1.0009, ончейн-реплей это
    подтвердил), а `preconf3@pending` сказал «ликвидируема» — и мы выстрелили по нему.
    Теперь такой вердикт ТОЛЬКО взводит: решает запечатанное состояние. Обратное
    направление не трогаем — «здорова» с pending остаётся терминальным, это
    консервативная сторона, и fail-closed от неё не страдает."""
    last = (None, None, None, "")
    _pending_not_authoritative = (
        bool(_svr_legs(record))
        and not bool(getattr(config, "MORPHO_PRECONF_AUTHORITATIVE_ON_SVR", False))
    )
    _pending_said_liq = ""
    _all = _get_confirm_fetchers()
    _pre = [c for c in _all if c[2] == "pending"]
    _rest = [c for c in _all if c[2] != "pending"]
    # G2: пока breaker разомкнут, preconf-звено пропускается целиком — иначе каждый
    # кандидат каскада платит его таймаут (150 мс) за заведомо известный отказ.
    # G1: из нескольких preconf-голов на ОДИН confirm пробуется ровно одна — бюджет
    # времени тот же, что был с единственным URL, но отказ одного узла больше не
    # стоит нам preconf-состояния: следующий вызов возьмёт следующую голову.
    _head: list = []
    # С4c: после Denim `pending` = `latest` — preconf-голова ничего не добавляет, а её узел может исчезнуть
    # (каждый отказ — таймаут 150 мс до размыкания breaker). На проде MORPHO_CONFIRM_PRECONF=0 с 09.2026.
    if _pre and _denim_on():
        _pre = []
    if _pre and not _preconf_cb_open():
        _i = _preconf_rr[0] % len(_pre)
        _preconf_rr[0] = (_preconf_rr[0] + 1) % max(1, len(_pre))
        _head = [_pre[_i]]
    # ── Раскладка не-preconf звеньев по узлам (2026-09-04) ─────────────────────────
    # Раньше КАЖДЫЙ кандидат каскада шёл в одно и то же второе звено. Бенч с сервера
    # на реальном payload'е confirm'а: у лучших провайдеров p50 10–22 мс, но всплеск
    # на 8 параллельных (= MORPHO_PARALLEL_CANDIDATES) даёт max 341–443 мс — то есть
    # ВЫШЕ MORPHO_CONFIRM_TIMEOUT_MS=250, и часть кандидатов каскада отваливалась бы
    # по таймауту в fail-CLOSED гейте, хотя провайдер жив.
    # Очередь создавали мы сами, в один узел. Разводим стартовую позицию по кругу:
    # восемь одновременных confirm'ов ложатся на разные эндпоинты (~1-2 на каждый
    # вместо 8), и каждый остаётся в своём p95, а не в хвосте общей очереди.
    # Ширина раскладки ограничена головой списка — там измеренно быстрые узлы
    # (Chainstack 10 / publicnode 16 / blastapi 22 / BlockPI 30 мс), дальше идут
    # заведомо более медленные и занятые (base.org, Tenderly), их в ротацию не берём.
    # BR15c: выделенный узел не крутится — он первый на каждом confirm, бесплатные за ним по кругу.
    _resv = [c for c in _rest if c[0] in _reserved_names]
    _rest = [c for c in _rest if c[0] not in _reserved_names]
    if _resv and (_resv_capped() or not use_reserved):
        _resv = []                                         # BR15c: потолок суток — слот бесплатным
    if _rest:
        _spread = max(1, min(_CONFIRM_SPREAD_N, len(_rest)))
        _off = _rest_rr[0] % _spread
        _rest_rr[0] = (_rest_rr[0] + 1) % _spread
        _rest = _rest[_off:] + _rest[:_off]
    _chain = _head + _resv + _rest
    _n_try = max(1, _CONFIRM_MAX_ENDPOINTS)
    _guard = _cv.fresh_guard()
    _stale_best: tuple | None = None       # BR3: самый свежий из устаревших ответов (verdict, price, state, src, blk)

    def _judge(name, tag, verdict, oracle_price, state, _blk):
        """Оценка одного ответа звена → решённый свежий ответ или None (идти дальше)."""
        nonlocal last, _pending_said_liq, _stale_best
        _is_preconf = tag == "pending"
        if _is_preconf:
            _preconf_cb_note(verdict is not None)
        if verdict is not None:
            _src = name + ("@pending" if tag else "")
            _cv.note("answers")
            _stale = _cv.is_stale(_blk)
            _cv.note_head(_blk)
            if _stale:
                if _guard:
                    _cv.note("stale")
                    _downgraded = _is_preconf and verdict is True and _pending_not_authoritative
                    if not _downgraded and (_stale_best is None or _blk > _stale_best[4]):
                        _stale_best = (verdict, oracle_price, state, _src, _blk)
                    if oracle_price and not last[1]:
                        last = (None, oracle_price, None, "")
                    return None
                _cv.note("would_stale")
            if _is_preconf and verdict is True and _pending_not_authoritative:
                _pending_said_liq = _src
                _confirm_src_stats["svr_pending_downgraded"] = (
                    _confirm_src_stats.get("svr_pending_downgraded", 0) + 1)
                if oracle_price and not last[1]:
                    last = (None, oracle_price, None, "")
                return None
            return (verdict, oracle_price, state, _src)
        if oracle_price and not last[1]:
            last = (None, oracle_price, None, "")
        return None

    def _take(name) -> bool:
        if name in _reserved_names and not use_reserved:
            return False                                   # BR20b: фоновый прогрев — без выделенного узла
        if name in _reserved_names and not _resv_take():
            return False                                   # BR15c: потолок суток — мимо выделенного
        if name in _reserved_names:
            _resv_last_use[0] = time.time()
        return True

    def _pass_seq(_items):
        """Один проход по звеньям. → (решённый свежий ответ | None, индекс звена в _chain)."""
        for _idx, (name, fetcher, tag) in _items:
            if not _take(name):
                continue
            try:
                verdict, oracle_price, state, _blk = _ask_confirm(fetcher, borrower, record, tag)
            except Exception:
                if tag == "pending":
                    _preconf_cb_note(False)
                continue
            _r = _judge(name, tag, verdict, oracle_price, state, _blk)
            if _r is not None:
                return _r, _idx
        return None, -1

    def _pass_hedged(_items):
        """BR17d: хедж. Следующее звено стартует параллельно, если текущее молчит дольше
        MORPHO_CONFIRM_HEDGE_MS (или уже ответило без решения), — вместо очереди
        «таймаут 250 мс → следующее». Побеждает первый решённый свежий ответ в порядке
        прихода; оценка ответа та же (_judge). Отставшие запросы дорабатывают в пуле."""
        from concurrent.futures import wait as _fwait, FIRST_COMPLETED as _FC
        pool = _get_hedge_pool()                           # DL: не _confirm_pool — см. _get_hedge_pool
        futs: dict = {}
        nxt = [0]
        _deadline = time.monotonic() + _HEDGE_DEADLINE_S

        def _launch_next() -> bool:
            while nxt[0] < len(_items):
                _idx, (name, fetcher, tag) = _items[nxt[0]]
                nxt[0] += 1
                if not _take(name):
                    continue
                futs[pool.submit(_ask_confirm, fetcher, borrower, record, tag)] = (_idx, name, tag)
                return True
            return False

        _launch_next()
        while futs:
            _more = nxt[0] < len(_items)
            _left = _deadline - time.monotonic()
            if _left <= 0:
                _cv.note("hedge_deadline")                 # DL: fail-closed, как сбой RPC
                return None, -1
            done, _ = _fwait(list(futs), timeout=(min(_CONFIRM_HEDGE_S, _left) if _more else _left),
                             return_when=_FC)
            if not done:
                if not _more:
                    continue                               # срок вышел — проверка в начале цикла
                _cv.note("hedged")
                _launch_next()
                continue
            for f in done:
                _idx, name, tag = futs.pop(f)
                try:
                    verdict, oracle_price, state, _blk = f.result()
                except Exception:
                    if tag == "pending":
                        _preconf_cb_note(False)
                    continue
                _r = _judge(name, tag, verdict, oracle_price, state, _blk)
                if _r is not None:
                    return _r, _idx
            if not futs:
                _launch_next()
        return None, -1

    def _pass(_items):
        if _CONFIRM_HEDGE_S > 0 and len(_items) > 1 and \
                all(t != "pending" for _, (_, _, t) in _items):
            return _pass_hedged(_items)
        return _pass_seq(_items)

    _got, _at = _pass(list(enumerate(_chain))[:_n_try])
    if _got is None and _guard and _stale_best is not None:
        # BR3 (N2b): все решённые ответы ниже головы — один переспрос через RECHECK_MS.
        _cv.note("all_stale")
        if _cv.recheck_s() > 0:
            time.sleep(_cv.recheck_s())
            _got, _at = _pass(list(enumerate(_chain))[:_n_try])
            _cv.note("recheck_ok" if _got is not None else "recheck_stale")
        if _got is None:
            # Свежего нет и после переспроса — решает самый свежий из устаревших ответов, как было до BR3.
            # Флаг добавляет шанс на свежий ответ и не отнимает выстрел: «ликвидируема» на блок раньше
            # почти всегда верно и сейчас, а ошибка стоит предпроверки v5 (MorphoSkipped ~81k газа),
            # тогда как fail-CLOSED здесь стоил бы приза.
            _got = (_stale_best[0], _stale_best[1], _stale_best[2], _stale_best[3] + "~stale")
    if _got is None:
        return last
    verdict, oracle_price, state, _src = _got
    if verdict is False and isinstance(state, dict) and _at >= 0:
        _got = _neg_confirm(borrower, record, _chain, _at, _got)
        verdict, _src = _got[0], _got[3]
    _confirm_src_stats[_src] = _confirm_src_stats.get(_src, 0) + 1
    if _pending_said_liq and verdict is False:
        # Расхождение узлов — ровно тот случай 15.09. Пишем его явно: без этой
        # строки в логе видно только «skip», и разбор снова идёт ончейн-сканом.
        print(f"[MORPHO_GATE] SVR pending-вердикт отклонён запечатанным "
              f"{borrower[:10]} {record.get('collateral_symbol')}/"
              f"{record.get('debt_symbol')}: {_pending_said_liq}=liq, {_src}=healthy")
    return _got


def _confirm_timed(borrower: str, record: dict) -> tuple:
    """CQ (30.10): (_confirm_sync, старт в потоке, конец в потоке) — confirm в строке выстрела делится на
    очередь пула / RPC / возврат в loop. Пролив 30.10: confirm p50 637 мс при eth_call 20–50 мс."""
    t0 = time.time()
    res = _confirm_sync(borrower, record)
    return res, t0, time.time()


def _ask_confirm(fetcher, borrower: str, record: dict, tag) -> tuple:
    """(verdict, oracle_price, state, block). Номер блока ответа (BR3) отдаёт только настоящий
    MorphoPositionsFetcher; подделки тестов и старые фетчеры — 3 элемента, блок 0 (= «не знаем»)."""
    if hasattr(fetcher, "_confirm_liquidatable"):
        res = fetcher.confirm_liquidatable(borrower, record, block_tag=tag, with_meta=True)
    else:
        res = fetcher.confirm_liquidatable(borrower, record, block_tag=tag)
    res = tuple(res or ())
    meta = res[3] if len(res) > 3 and isinstance(res[3], dict) else {}
    blk = int(meta.get("block", 0) or 0)
    state = res[2] if len(res) > 2 else None
    if blk and isinstance(state, dict):
        # BR19b: блок состояния едет вместе с ним — множитель разлока из флешблока
        # применим только к состоянию СТАРШЕ блока разлока (preconf_price_ratio).
        state = {**state, "_blk": blk}
    return (res[0] if res else None, res[1] if len(res) > 1 else None, state, blk)


def _second_opinion(borrower: str, record: dict, chain: list, at: int):
    """Следующее `latest`-звено цепочки после `at` (за пределами MAX_ENDPOINTS — отказ латентности
    не стоит). → (verdict | None, oracle_price, state, src); None — сбой, устаревший ответ или звеньев нет."""
    for name, fetcher, tag in chain[at + 1:]:
        if tag == "pending":
            continue
        if name in _reserved_names and not _resv_take():
            continue                                       # BR15c: потолок суток
        try:
            v, p, st, blk = _ask_confirm(fetcher, borrower, record, tag)
        except Exception:
            return (None, None, None, name)
        _stale = _cv.is_stale(blk)
        _cv.note_head(blk)
        if v is None or _stale:
            return (None, p, None, name)
        return (v, p, st, name)
    return (None, None, None, "")


# BR3: тень N2 исполняется в пуле confirm (вердикт уже отдан); тесты подменяют на синхронный вызов.
def _shadow_submit(fn) -> None:
    _get_confirm_pool().submit(fn)


def _neg_confirm(borrower: str, record: dict, chain: list, at: int, first: tuple) -> tuple:
    """BR3 (N2): отказ «здорова» у границы (HF в [1; NEG_HF_MAX)) подтверждает второй узел.

    on:  второй свежий «ликвидируема» → его вердикт (overruled); «здорова» → confirmed; сбой/устарел →
         unconfirmed, отказ первого остаётся (как было — skip / ARMED, fail-CLOSED не меняется).
    off: тень в пуле confirm — would_*; возвращается первый ответ без задержки."""
    state = first[2]
    try:
        hf = float(state.get("hf", 0.0) or 0.0)
    except Exception:
        return first
    if not (1.0 <= hf < _cv.neg_hf_max()):
        return first
    _cv.note("neg")
    host = first[3]
    if not _cv.neg_confirm():
        def _shadow():
            try:
                v2 = _second_opinion(borrower, record, chain, at)[0]
            except Exception:
                v2 = None
            _cv.note("would_overrule" if v2 is True else "would_confirm" if v2 is False
                     else "would_unconfirmed", host)
        try:
            _shadow_submit(_shadow)
        except Exception:
            _cv.note("would_unconfirmed")
        return first
    v2, p2, st2, name2 = _second_opinion(borrower, record, chain, at)
    if v2 is True:
        _cv.note("overruled", host)
        _hf2 = st2.get("hf") if isinstance(st2, dict) else None
        print(f"[MORPHO_GATE] отказ снят вторым узлом {borrower[:10]} "
              f"{record.get('collateral_symbol')}/{record.get('debt_symbol')}: "
              f"{host}=healthy(hf={hf:.4f}), {name2}=liq"
              f"{f'(hf={_hf2:.4f})' if _hf2 else ''}")
        return (True, p2, st2, f"{name2}(overrule {host})")
    _cv.note("confirmed" if v2 is False else "unconfirmed")
    return first

# P1-1 (2026-08-21, execution-pipeline review): до этого morpho_gate не писал в
# `liq_gate_skips` НИ ОДНОЙ строки — за 9 суток боевого режима единственным следом гейта был
# один `print` без пары, market_id и ончейн-HF, и весь разбор пришлось делать по journald +
# внешнему ончейн-скану. Пишем каждый скип ниже триггера: пара, market_id, модельный HF,
# авторитетный ончейн-HF, причина. Стоимость — put_nowait в очередь, дренаж отдельным
# демоном (тот же, что у Aave: sniper_loop поднимает `gate_skip_drain`).
_GATE_LOG_HF_MAX_MORPHO = float(getattr(config, "MORPHO_GATE_LOG_HF_MAX", 1.05))


def _gs(gate: str, reason: str, borrower: str, record: dict, coll_sym: str, loan_sym: str,
        hf: float, t_wake: float, *, onchain_hf: float | None = None,
        profit: float = 0.0) -> None:
    """Fire-and-forget gate-skip row. Never raises — telemetry must not break the gate."""
    try:
        from workers.sniper_gates import _log_gs
        _log_gs(gate, reason, borrower, coll_sym, loan_sym, hf, t_wake,
                path=EXEC_PATH_PROTOCOL_MORPHO,
                oracle_price=_engine_price_fn(coll_sym) or 0.0,
                liq_price=float(record.get("liq_price", 0.0) or 0.0),
                profit=profit,
                market_id=str(record.get("market_id") or "") or None,
                onchain_hf=onchain_hf,
                hf_max=_GATE_LOG_HF_MAX_MORPHO)
    except Exception:
        pass


# F1/F4 (пролив 30/31.08): модель обязана видеть PRECONF-цену.
# Без этого вся связка бессмысленна: confirm научился судить по состоянию флешблока, а
# триггер по-прежнему считал HF по цене ЗАПЕЧАТАННОГО блока — то есть до гейта кандидат
# просто не доходил бы, и preconf-фора терялась на шаг раньше, чем её чинил F1.
# Безопасность: pending-цена только ПРЕДЛАГАЕТ (это wake-эвристика), решает по-прежнему
# ончейн-confirm. У самой цены есть и гейт монотонности по round_id, и TTL, и гашение
# при ревертнувшемся transmit'е (FIX-REVERTED-TRANSMIT) — все три уже в price_cache.
_MODEL_USES_PRECONF = bool(getattr(config, "MORPHO_MODEL_USES_PRECONF_PRICE", True))


def _engine_price_fn(sym: str):
    """USD price for compute_live_hf_morpho: preconf oracle price when one is in flight,
    else the engine oracle reading (→ plain price fallback).
    Stables resolve to $1 (no Chainlink feed streamed for them)."""
    if sym in config.STABLECOINS:
        return 1.0
    if _MODEL_USES_PRECONF:
        from cache.price_cache import get_oracle_pending_price as _pending_p
        p = _pending_p(sym)
        if p and p > 0:
            return p
    return _get_oracle_price(sym) or _get_price(sym)


def _price_event_ts(coll_sym: str, loan_sym: str) -> float | None:
    """G3: когда preconf-фид записал цену, разбудившую этот файр (самая свежая из ног).

    Именно от неё считается наш бюджет: 02.09 движок проснулся через 340 мс после блока
    с transmit'ом, а отправил через 2 625 мс — и без этой метки «2 625» невозможно было
    разложить на слагаемые (лог рапортовал queue=2625ms hf=0.0 decision=0.0)."""
    from cache.price_cache import get_oracle_pending_at as _pend_at
    ts = [t for t in (_pend_at(coll_sym), _pend_at(loan_sym) if loan_sym else None) if t]
    return max(ts) if ts else None


def v5_gas_for_plan(plan: dict | None) -> tuple[int, int]:
    """(gas_limit, expected_gas) файра. B5b: у плана v5 газ посчитан по ногам и хопам
    (квитанции форка 15.09) — лимит = газ × MORPHO_V5_GAS_LIMIT_MULT, а ставка делится на
    сам газ плана. Резерв ноды gas_limit × maxFee падает: одна нога ~0.5M вместо 1.4M.
    Иначе — как было: лимит MORPHO_GAS_LIMIT, делитель GAS_TIP_EXPECTED_GAS."""
    if plan and plan.get("v5") and int(plan.get("gas_estimate", 0) or 0) > 0:
        exp = int(plan["gas_estimate"])
        mult = float(getattr(config, "MORPHO_V5_GAS_LIMIT_MULT", 1.3))
        return max(exp, int(exp * mult)), exp
    return _GAS_MORPHO, 0


# ── PR2132-B (пролив 17.10 21:38): оценка на снимке — вне цикла событий и с кэшем ────────────
# Раунд cbXRP 32 цели: каждый проход гейта (пробуждения + armed-перепроверка раз в 400 мс) строил
# план v5 (plan_split, сотни мс CPU) прямо в цикле событий, ДО проверки «чужая ликвидация уже во
# флешблоке». LOOP_STALL 0.3–1 с; после разлока гейт дошёл до целей бэкранеров через 1.6–6.2 с, а
# отправка подписанных выстрелов на разлок шла 175–870 мс. Флаг MORPHO_GATE_FAST_EST: проверка
# preconf_liquidated — до оценки; оценка на снимке — в пуле morpho_est, кэш на MORPHO_EST_CACHE_SEC
# по (позиция не изменилась); план на подтверждённом состоянии — в том же пуле. 0 = как было.
# `[MORPHO_GATE] est_stats` — раз в 60 с в обоих состояниях.
_est_pool = None
_est_pool_lock = threading.Lock()
_est_cache: dict = {}                  # borrower → (ts, ключ позиции, est)
_est_stats = {"n": 0, "hit": 0, "ms": [], "last": 0.0}
_EST_KEY_FIELDS = ("market_id", "collateral_raw", "borrow_shares", "collateral_tokens",
                   "base_debt_tokens")


def _fast_est() -> bool:
    return bool(getattr(config, "MORPHO_GATE_FAST_EST", False))


def _get_est_pool():
    global _est_pool
    if _est_pool is not None:
        return _est_pool
    with _est_pool_lock:
        if _est_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _est_pool = ThreadPoolExecutor(
                max_workers=max(1, int(getattr(config, "MORPHO_EST_POOL_WORKERS", 2))),
                thread_name_prefix="morpho_est")
    return _est_pool


def _est_note(ms: float | None, hit: bool, now: float) -> None:
    st = _est_stats
    st["n"] += 1
    if hit:
        st["hit"] += 1
    elif ms is not None:
        st["ms"].append(ms)
    if now - st["last"] >= 60.0:
        m = sorted(st["ms"])
        q = f"p50={m[len(m) // 2]:.0f}ms max={m[-1]:.0f}ms" if m else "p50=- max=-"
        print(f"[MORPHO_GATE] est_stats 60s: n={st['n']} cache_hit={st['hit']} computed={len(m)} {q} "
              f"fast={'on' if _fast_est() else 'off'}")
        st.update(n=0, hit=0, ms=[], last=now)


async def _snapshot_estimate(adapter, borrower: str, record: dict, now: float) -> float:
    """Оценка на снимке (мягкий фильтр: на подтверждённом состоянии план строится заново)."""
    if not _fast_est():
        t = time.perf_counter()
        est = _estimate_profit_usd(adapter, record)
        _est_note((time.perf_counter() - t) * 1000.0, False, now)
        return est
    key = tuple(record.get(k) for k in _EST_KEY_FIELDS)
    hit = _est_cache.get(borrower)
    if hit and hit[1] == key and now - hit[0] <= float(getattr(config, "MORPHO_EST_CACHE_SEC", 3.0)):
        _est_note(None, True, now)
        return hit[2]
    t = time.perf_counter()
    est = await asyncio.get_running_loop().run_in_executor(
        _get_est_pool(), _estimate_profit_usd, adapter, record)
    _est_note((time.perf_counter() - t) * 1000.0, False, now)
    if len(_est_cache) > 5000:
        _est_cache.clear()
    _est_cache[borrower] = (now, key, est)
    return est


def _plan_confirmed(adapter, record: dict, fresh_state: dict) -> tuple:
    plan = adapter.plan_liquidation(record, fresh_state)
    return plan, _estimate_profit_usd(adapter, record, plan)


def _estimate_profit_usd(adapter, record: dict, plan: dict | None = None) -> float:
    """Soft economic gate, delegated to MorphoAdapter.estimate_net_profit_usd so it prices the
    SIZING THAT WILL BE FIRED (depth-capped seize, flash buffer, swap fee, slippage, gas) —
    fixplan B3б/D3. The old version was `debt_usd × liq_bonus − flash_fee − $0.20`: gross
    incentive on the full debt, with none of the costs that actually bind the contract's
    amountOutMinimum, so it passed fires that could only revert. The on-chain min_profit_wei
    in the calldata remains the hard backstop."""
    return adapter.estimate_net_profit_usd(record, plan)


_UNLOCK_LANDED_SEC = float(getattr(config, "MORPHO_UNLOCK_LANDED_SEC", 12.0))


def _unlock_landed(sym: str, now: float | None = None):
    """BR19b: разлок `sym`, увиденный во флешблоке не старше MORPHO_UNLOCK_LANDED_SEC."""
    if not sym or _UNLOCK_LANDED_SEC <= 0:
        return None
    try:
        from cache.price_cache import get_svr_unlock_landed as _landed
        return _landed(sym, _UNLOCK_LANDED_SEC, now)
    except Exception:
        return None


def _svr_assets() -> frozenset:
    return getattr(config, "SVR_AFFECTED_ASSETS",
                   getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset()))


def preconf_price_ratio(coll_sym: str, loan_sym: str, state_blk: int = 0) -> float | None:
    """F1-b: во сколько раз курс коллатераль/лоан по PRECONF-ценам отличается от курса по
    ЗАПЕЧАТАННЫМ. None — двигать нечего (ни по одному активу нет пендинга).

    Обе цены берутся из ОДНОГО источника — Chainlink-стрима движка: `pending` из
    flashblocks_feed (AnswerUpdated, увиденный в ещё не запечатанном блоке) против
    `sealed` (последний подтверждённый раунд). Именно поэтому постоянное смещение между
    USD-базисом движка и оракулом конкретного рынка (1–3% на wstETH/weETH — то, что
    чинил P1-2) здесь СОКРАЩАЕТСЯ: оно одинаково в числителе и знаменателе.
    Стейблы фиксируются на 1.0 — Chainlink-фида для них движок не стримит."""
    from cache.price_cache import get_oracle_pending_price as _pend

    def _leg(sym: str):
        if not sym or sym in config.STABLECOINS:
            return 1.0
        # BR19b: разлок Atlas уже во флешблоке, а состояние confirm'а — из блока ДО него
        # (оракул рынка ещё отдаёт применённую цену) → двигаем на «цена раунда / применённая».
        # Состояние того же блока или новее уже содержит разлок — двигать нельзя (двойной
        # счёт); блок неизвестен (0) — тоже нельзя, консервативно.
        _ul = _unlock_landed(sym)
        if _ul and _ul[2] > 0 and state_blk and state_blk < _ul[1]:
            return _ul[2]
        # BR19b: pending-цена SVR-фида до разлока в оракуле рынка не читается (см. config,
        # F1-b выключен с 01.09) — без общего флага такую ногу не двигаем. Не-SVR фид (OCR2,
        # напр. CBETH/USD с 13.10) применяется в блоке transmit'а — ровно тот случай, ради
        # которого F1-b оставлен в коде.
        if not _CONFIRM_PRECONF_RATIO and sym in _svr_assets():
            return 1.0
        p = _pend(sym)
        if not p or p <= 0:
            return 1.0
        sealed = _get_oracle_price(sym) or _get_price(sym)
        if not sealed or sealed <= 0:
            return None            # нечем нормировать → не двигаем (fail-closed)
        return p / sealed

    c, l = _leg(coll_sym), _leg(loan_sym)
    if c is None or l is None:
        return None
    ratio = c / l
    return None if ratio == 1.0 else ratio


# F2: окрестность единицы, в которой отказ confirm'а объясним «цена ещё не приземлилась».
# Шире — и мы начнём взводить здоровые позиции, тратя перепроверки впустую; уже — и не
# поймаем те самые +0.0053, которыми ночь 30/31.08 и была отсечена (замер: дельта
# hf_onchain − hf_model = +0.0053 на cbXRP/cbDOGE, +0.0109 на weETH/WETH).
_ARMED_ONCHAIN_HF_MAX = float(getattr(config, "MORPHO_ARMED_ONCHAIN_HF_MAX", 1.02))


def _should_arm(coll_sym: str, loan_sym: str, onchain_hf: float | None) -> bool:
    """Взводить ли кандидата после вердикта «здорова». True только когда расхождение
    правдоподобно объясняется НЕприземлившимся transmit'ом, а не здоровьем позиции."""
    if onchain_hf is None or not (1.0 <= onchain_hf < _ARMED_ONCHAIN_HF_MAX):
        return False
    from cache.price_cache import is_oracle_pending as _is_pending
    return bool(_is_pending(coll_sym) or (loan_sym and _is_pending(loan_sym)))


def _preconf_liq_skip(stage: str, borrower: str, record: dict, coll_sym: str,
                      loan_sym: str, trigger_hf: float, t_wake: float,
                      onchain_hf: float | None, est_profit: float | None) -> bool:
    """BR16a/BR16c: True → чужая ликвидация `borrower` замечена лентой флешблоков
    не позже MORPHO_SKIP_PRECONF_LIQ_SEC назад, стрелять нельзя.

    Каскад 08.10 15:36/16:02: лента видела ликвидацию целей за 0.4–3 с до выстрела, а
    confirm@latest её не видел — tx ложились в MorphoSkipped (HEALTHY после частичной,
    NO_DEBT после полной). Остаток после частичной ликвидации без нового раунда цены
    ликвидируемым не становится (08.10: 8 из 8 → HEALTHY).
    Вызывается дважды: до confirm (`pre_confirm`) и перед захватом/nonce/подписью
    (`pre_sign`, BR16c) — confirm длится 0.2–1.1 с, за это время соперник успевает
    появиться в ленте (реплей 08.10: 8 → 13 отсечённых из 21)."""
    win = float(getattr(config, "MORPHO_SKIP_PRECONF_LIQ_SEC", 12.0))
    if win <= 0:
        return False
    if stage == "pre_sign" and not bool(getattr(config, "MORPHO_PRECONF_LIQ_RECHECK", True)):
        return False
    try:
        from services.flashblocks_feed import preconf_liquidated_age as _pl_age
        age = _pl_age(borrower)
    except Exception:
        return False
    if age is None or age > win:
        return False
    print(f"[MORPHO_GATE] preconf_liquidated {age:.2f}s назад ({stage}) → skip "
          f"{borrower[:10]} {coll_sym}/{loan_sym} (hf_model={trigger_hf:.4f}, "
          f"est={'n/a' if est_profit is None else f'${est_profit:.2f}'})")
    _gs("MORPHO_PRECONF_LIQ", f"preconf_liquidated_{stage}", borrower, record, coll_sym,
        loan_sym, trigger_hf, t_wake, onchain_hf=onchain_hf or None, profit=est_profit or 0.0)
    return True


_ple_logged: dict = {}
_ple_stats = {"skips": 0, "logged": 0}


def _preconf_early_skip(borrower: str, coll_sym: str, loan_sym: str, hf: float, now: float) -> bool:
    if not bool(getattr(config, "MORPHO_PRECONF_EARLY_SKIP", True)):
        return False
    win = float(getattr(config, "MORPHO_SKIP_PRECONF_LIQ_SEC", 12.0))
    if win <= 0:
        return False
    try:
        from services.flashblocks_feed import preconf_liquidated_age as _pl_age
        age = _pl_age(borrower)
    except Exception:
        return False
    if age is None or age > win:
        return False
    _ple_stats["skips"] += 1
    every = float(getattr(config, "MORPHO_PRECONF_EARLY_LOG_SEC", 5.0))
    if now - _ple_logged.get(borrower, 0.0) >= every:
        _ple_logged[borrower] = now
        _ple_stats["logged"] += 1
        if len(_ple_logged) > 4096:
            for k in [k for k, t in _ple_logged.items() if now - t > 60.0]:
                _ple_logged.pop(k, None)
        print(f"[MORPHO_GATE] preconf_liquidated {age:.2f}s назад (early) → skip {borrower[:10]} {coll_sym}/{loan_sym} "
              f"(hf={hf:.4f}; ранних пропусков всего {_ple_stats['skips']})")
    return True


async def try_execute_morpho(adapter, borrower, pos, *args, **kwargs) -> bool:
    """LV: вход в гейт под учётом сторожа живости (services.sniper_liveness) — вызов, висящий
    дольше MORPHO_LIVENESS_GATE_STUCK_SEC, значит, что снайпер не работает (15.10 — 2.5 ч)."""
    from services import sniper_liveness as _lv
    _i = _lv.gate_enter(str(borrower)[:10])
    try:
        return await _try_execute_morpho_impl(adapter, borrower, pos, *args, **kwargs)
    finally:
        _lv.gate_exit(_i)


async def _try_execute_morpho_impl(
    adapter, borrower, pos, coll_symbol, debt_symbol, price, hf,
    t_wake, account, contract_addr, effective_min_profit, effective_drift_max,
    *, operator=None, is_debt_side=False, oracle_confirmed=False,
    from_armed: bool = False, **kwargs,
) -> bool:
    """Morpho gate chain. Returns True iff a TX was broadcast (or DRY_RUN would have).

    `from_armed` (F2) — вызов пришёл из armed-очереди. Тогда повторное взведение не
    делается: дедлайн уже поставлен при первом отказе, и продлевать его перепроверками
    значило бы держать мёртвого кандидата в очереди бесконечно."""
    now = time.time()
    _t_gate = now          # G3: вход в гейт по ЭТОМУ кандидату

    if is_executing(borrower):
        return False
    cd = _get_cooldowns().get(borrower, 0.0)
    if cd and cd > now:
        _gs("MORPHO_GATE0", "cooldown", borrower, _mrec.get(borrower) or {},
            coll_symbol, debt_symbol, float(hf or 0.0), t_wake)
        return False
    record = _mrec.get(borrower)
    if record is None:
        _gs("MORPHO_GATE0", "no_record", borrower, {}, coll_symbol, debt_symbol,
            float(hf or 0.0), t_wake)
        return False

    coll_sym = record.get("collateral_symbol", coll_symbol)
    loan_sym = record.get("debt_symbol", debt_symbol)

    # PLE (08.11 пролив): позицию уже ликвидировали во флешблоке — выход ДО HF/safety floor/маршрута. В 21:55 гейт
    # 1993 раза за минуту перепроверял ликвидированных (один заёмщик — до 36 раз): CPU горячего цикла, и перебор
    # раунда (svr_round) делил с ним ядро GIL → 4–6.8 с вместо 0.6. Решение то же (с FAST_EST проверка и так стояла
    # до оценки/armed/confirm), строка — не чаще раза в MORPHO_PRECONF_EARLY_LOG_SEC на заёмщика.
    if _preconf_early_skip(borrower, coll_sym, loan_sym, float(hf or 0.0), now):
        return False

    # ── (1) ORACLE path: live HF (engine USD basis) below the exec threshold ────
    hf_oracle = compute_live_hf_morpho(record, _engine_price_fn)
    # FIX-GATE12-STALE-LIQ parity: stricter buffer when the record's liq_price is stale (>5s),
    # so a 5-6s-old snapshot priced with a live feed can't fire on a hair-below-1 model HF.
    _liq_age = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now)  # ts=0 → stale → strict
    _hf_threshold = 0.99917 if _liq_age > 5.0 else _HF_EXEC_THRESHOLD
    fire_oracle = hf_oracle is not None and hf_oracle < _hf_threshold

    # ── (2) SWEEPER path: fresh on-chain HF<1 from the refresh worker (S4) ──────
    onchain_hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
    onchain_age = safe_age(getattr(pos, "onchain_hf_at", 0.0), now=now, never=1e9)
    fire_sweeper = (0.0 < onchain_hf < 1.0 and onchain_age <= _SWEEPER_MAX_AGE_SEC
                    and (hf_oracle is None or hf_oracle < 1.01))

    if not (fire_oracle or fire_sweeper):
        return False
    trigger_hf = hf_oracle if fire_oracle else onchain_hf
    trigger_reason = "morpho_oracle" if fire_oracle else "morpho_sweeper"

    # ── SHARED SAFETY FLOOR (core.gates) ────────────────────────────────────────
    # Universal cold-start / price-sanity / stale / circuit-breaker gates the thin gate lacks.
    _price_syms = [coll_sym]
    if loan_sym and loan_sym != coll_sym:
        _price_syms.append(loan_sym)
    # B1 (ревью 27.09 §4.1): с confirm'ом возраст записи решает он, а не пол — 15.09 пол
    # отсёк весь каскад cbXRP по `stale` ДО единой ончейн-проверки.
    _confirm_follows = _STALE_DEFERS and _ONCHAIN_CONFIRM
    _floor = _SafetyGateFloor.check(
        adapter, borrower, pos, price_symbols=_price_syms,
        is_sweeper=fire_sweeper, confirm_follows=_confirm_follows, now=now,
    )
    if not _floor.ok:
        print(f"[MORPHO_GATE] safety floor blocked {borrower[:10]} "
              f"({_floor.reason}, hf={trigger_hf:.4f}, {trigger_reason})")
        _gs("MORPHO_FLOOR", _floor.reason, borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, onchain_hf=onchain_hf or None)
        return False
    if _confirm_follows and not fire_sweeper and not adapter.position_fresh(pos, now):
        # Метрика приёмки во включённом состоянии (при выключенном — строка `stale` выше).
        if now - _stale_logged.get(borrower, 0.0) >= _STALE_LOG_EVERY_SEC:
            _stale_logged[borrower] = now
            print(f"[MORPHO_GATE] stale record → confirm decides {borrower[:10]} "
                  f"(age={_liq_age:.0f}s, hf={trigger_hf:.4f}, {trigger_reason})")

    # ── collateral gate (§3.5): must have an atomic swap route (skip exotic RWA) ─
    if not adapter.has_swap_route(coll_sym, loan_sym):
        print(f"[MORPHO_GATE] no swap route {coll_sym}→{loan_sym} → skip {borrower[:10]} (exotic)")
        _gs("MORPHO_ROUTE", "no_swap_route", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, onchain_hf=onchain_hf or None)
        return False

    # ── economic guard (hard backstop = on-chain min_profit_wei in the calldata) ─
    # Priced on the snapshot here; re-priced below on the confirm's fresh state.
    min_profit = max(float(effective_min_profit or 0.0),
                     float(getattr(config, "MORPHO_MIN_PROFIT_USD", 3.0)))
    # PR2132-B: чужая ликвидация уже во флешблоке — отсечь до плана v5 (проверка — словарь)
    if _fast_est() and _preconf_liq_skip("pre_confirm", borrower, record, coll_sym, loan_sym,
                                         trigger_hf, t_wake, onchain_hf, None):
        return False
    est_profit = await _snapshot_estimate(adapter, borrower, record, now)
    if est_profit < min_profit:
        _gs("MORPHO_PROFIT", "low_profit_snapshot", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, onchain_hf=onchain_hf or None, profit=est_profit)
        return False

    if operator is None:
        _gs("MORPHO_EXEC", "no_operator", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, onchain_hf=onchain_hf or None, profit=est_profit)
        return False

    target_addr = adapter.contract_address

    # ── H2-1(a): GATE 12s ДЛЯ MORPHO — цена раунда ещё не применена ─────────────
    # Зеркало `svr_price_not_applied` из sniper_gates, которого у Morpho не было вовсе.
    # Стоит ДО confirm'а намеренно: это не «ещё одно мнение», а знание о том, что любой
    # confirm сейчас обязан сказать «здорова», и стоить он будет RPC-запроса в каскаде.
    #
    # Замер 2026-09-15 (cbDOGE/USDC, market 0x73527ddd…): AnswerUpdated в блоке
    # 51347148 (ts 1789483643) → цена оракула рынка сменилась ровно в 51347154
    # (ts 1789483655), cutoff = 10 с, SecondaryRoundIdUpdated не было НИ ОДНОГО.
    # Мы выстрелили в 51347149 — за 5 блоков до того, как цена вообще появилась.
    # Позицию через 10 с забрал `0x759915f8` с премией $2 445.63.
    #
    # Кандидат не выбрасывается, а ВЗВОДИТСЯ: apply_ts детерминирован, и armed-очередь
    # (её TTL теперь перекрывает окно, H2-2) доводит его до честной гонки в apply-блоке.
    # `from_armed` НЕ исключён: взведённый кандидат перепроверяется каждые 400 мс всё
    # окно, и стрелять ему так же рано, как и первому вызову. Исключение только в том,
    # что повторно взводить его не надо — дедлайн уже поставлен.
    _svr_block = _svr_apply_blocked(record, now)
    if _svr_block:
        _sym, (_apply_ts, _rnd_price, _rnd) = _svr_block
        _armed_ok = (not from_armed) and _armed_q.enabled() and _armed_q.arm(
            borrower, coll_symbol, pos, trigger_hf, now=now)
        _state = "ARMED" if _armed_ok else ("held" if from_armed else "skip")
        print(f"[MORPHO_GATE] SVR цена не применена ({_sym} round={_rnd}, "
              f"apply через {_apply_ts - now:.1f}s) → {_state} "
              f"{borrower[:10]} {coll_sym}/{loan_sym} (hf_model={trigger_hf:.4f}, "
              f"est=${est_profit:.2f}, mid={str(record.get('market_id', ''))[:10]})")
        _gs("MORPHO_SVR", "svr_price_not_applied", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, onchain_hf=onchain_hf or None, profit=est_profit)
        return False

    # ── BR16a: чужая ликвидация уже во флешблоке → не стрелять ──────────────────
    if _preconf_liq_skip("pre_confirm", borrower, record, coll_sym, loan_sym,
                         trigger_hf, t_wake, onchain_hf, est_profit):
        return False

    # ── ON-CHAIN CONFIRM (§3.4): recompute HF<1 from fresh position+market+oracle ─
    # No isLiquidatable() view → the confirm IS the authority. Fail-CLOSED on any RPC error /
    # timeout / undecodable (RPC blip = skip this tick, retried next wake) — never fire blind.
    # Runs BEFORE the calldata is built (B2): it returns the fresh oracle price + amounts, and
    # sizing built on those needs no fat safety buffer to survive a stale snapshot.
    fresh_state = None
    confirm_src = ""
    _t_confirm_start = _t_confirm_done = 0.0
    _t_cq = _t_cr = 0.0
    if _ONCHAIN_CONFIRM:
        _t_confirm_start = time.time()
        try:
            # C2: off the event loop — the confirm is a BLOCKING eth_call and a cascade of
            # N candidates used to freeze every other coroutine for N × timeout.
            # G2: в СВОЁМ пуле, а не в дефолтном executor'е loop'а (6 потоков на 2 vCPU
            # против MORPHO_PARALLEL_CANDIDATES=8 — каскад сериализовался).
            _res, _t_cq, _t_cr = await asyncio.get_running_loop().run_in_executor(
                _get_confirm_pool(), _confirm_timed, borrower, record)
            verdict, oracle_price, fresh_state = _res[0], _res[1], _res[2]
            confirm_src = _res[3] if len(_res) > 3 else ""
        except Exception:
            verdict, oracle_price = None, None
        _t_confirm_done = time.time()
        if oracle_price:
            _moc.set_oracle_price(record.get("market_id", ""), oracle_price, now)

        _onchain_hf = None
        if isinstance(fresh_state, dict):
            _onchain_hf = float(fresh_state.get("hf", 0.0) or 0.0) or None

        # ── F1-b: тот же вердикт, но по PRECONF-цене ──────────────────────────────
        # Стоит ДО ветки скипа намеренно: это не «ещё одна причина не стрелять», а
        # второй, независимый путь к правильному вердикту, когда preconf-звено цепочки
        # не пропустили (замер: бесплатный публичный узел отдаёт `over rate limit`).
        # Суммы с `latest` авторитетны — transmit их не меняет; устарело ровно одно
        # число, цена оракула, что ночь 30/31.08 и показала константной дельтой.
        # Двигаем ончейн-HF по отношению preconf/sealed; только ВВЕРХ по агрессии
        # (False→True), только в узкой окрестности единицы, и цену в fresh_state
        # правим синхронно, чтобы сайзинг считался по той цене, которую встретит
        # транзакция.
        if ((_CONFIRM_PRECONF_RATIO or _RATIO_SAFE_LEGS)
                and verdict is False and _onchain_hf is not None
                and 1.0 <= _onchain_hf < _ARMED_ONCHAIN_HF_MAX
                and isinstance(fresh_state, dict)):
            _ratio = preconf_price_ratio(coll_sym, loan_sym,
                                         int(fresh_state.get("_blk", 0) or 0))
            if _ratio and _ratio > 0 and _onchain_hf * _ratio < 1.0:
                _hf_adj = _onchain_hf * _ratio
                fresh_state = dict(fresh_state)
                fresh_state["hf"] = _hf_adj
                _op = int(fresh_state.get("oracle_price", 0) or 0)
                if _op > 0:
                    fresh_state["oracle_price"] = int(_op * _ratio)
                    oracle_price = fresh_state["oracle_price"]
                verdict, confirm_src = True, "preconf_ratio"
                _confirm_src_stats["preconf_ratio"] = (
                    _confirm_src_stats.get("preconf_ratio", 0) + 1)
                print(f"[MORPHO_GATE] preconf_ratio {borrower[:10]} {coll_sym}/{loan_sym} "
                      f"hf_onchain={_onchain_hf:.4f} × {_ratio:.6f} → {_hf_adj:.4f} "
                      f"(mid={str(record.get('market_id', ''))[:10]})")

        if not verdict:
            # ── F2: взвести вместо того, чтобы выбросить ───────────────────────────
            # Единственная причина отказа — «ончейн-цена ещё старая»? Тогда кандидат
            # уходит в armed-очередь и перепроверяется ещё ~3 блока. Условия узкие
            # намеренно (см. модуль morpho_armed): явное False, HF в окрестности
            # единицы, и по активу реально висит preconf-пендинг.
            _armed_now = False
            if (verdict is False and not from_armed
                    and _armed_q.enabled() and _should_arm(coll_sym, loan_sym, _onchain_hf)):
                _armed_now = _armed_q.arm(borrower, coll_symbol, pos, trigger_hf, now=now)
            # F18: «здорова» без state = позиция закрыта (ликвидирована/погашена, долг — пыль).
            _closed = verdict is False and not isinstance(fresh_state, dict)
            _reason = ("position closed (not liquidatable: liquidated/repaid)" if _closed
                       else "onchain HF≥1 (not liquidatable)" if verdict is False
                       else "confirm RPC error/timeout")
            print(f"[MORPHO_GATE] {_reason} → "
                  f"{'ARMED' if _armed_now else 'skip'} {borrower[:10]} {coll_sym}/{loan_sym} "
                  f"(hf_model={trigger_hf:.4f}, hf_onchain="
                  f"{f'{_onchain_hf:.4f}' if _onchain_hf else 'n/a'}, {trigger_reason}, "
                  f"src={confirm_src or 'none'}, "
                  f"mid={str(record.get('market_id', ''))[:10]})")
            _gs("MORPHO_CONFIRM",
                ("armed_awaiting_transmit" if _armed_now
                 else "position_closed" if _closed
                 else "onchain_hf_ge_1" if verdict is False else "confirm_rpc_error"),
                borrower, record, coll_sym, loan_sym, trigger_hf, t_wake,
                onchain_hf=_onchain_hf, profit=est_profit)
            return False
    _armed_q.disarm(borrower)

    # ── calldata: rebuilt on the confirmed state; presigned only as the fallback ─
    # With fresh_state in hand the rebuild is strictly better than the cached blob (fresh
    # oracle price → exact repaid, fresh borrow → correct §3.7 clamp, fresh deadline).
    calldata = None
    plan = None
    if fresh_state:
        try:
            if _fast_est():                     # PR2132-B: план v5 — вне цикла событий
                plan, est_profit = await asyncio.get_running_loop().run_in_executor(
                    _get_est_pool(), _plan_confirmed, adapter, record, fresh_state)
            else:
                plan = adapter.plan_liquidation(record, fresh_state)
                est_profit = _estimate_profit_usd(adapter, record, plan)
            if est_profit < min_profit:
                print(f"[MORPHO_GATE] unprofitable on confirmed state → skip {borrower[:10]} "
                      f"(est=${est_profit:.2f} < ${min_profit:.2f}, {trigger_reason})")
                _gs("MORPHO_PROFIT", "low_profit_confirmed", borrower, record, coll_sym,
                    loan_sym, trigger_hf, t_wake,
                    onchain_hf=float(fresh_state.get("hf", 0.0) or 0.0) or None,
                    profit=est_profit)
                return False
            calldata = adapter.build_liquidation(record, borrower, fresh_state, plan)
        except Exception as e:
            print(f"[MORPHO_GATE] build_calldata (confirmed) error {borrower[:10]}: {e}")
            _gs("MORPHO_EXEC", "build_calldata_confirmed_error", borrower, record, coll_sym,
                loan_sym, trigger_hf, t_wake, profit=est_profit)
            return False
    if not calldata and config.morpho_v5_active():
        # B5b: на v5 pre_calldata не берём — ноги считаются по ЖИВОМУ состоянию пулов
        # (выход и глубина дрейфуют за минуты), а план нужен ниже для газа и ставки.
        try:
            plan = adapter.plan_liquidation(record)
            calldata = adapter.build_liquidation(record, borrower, None, plan)
        except Exception as e:
            print(f"[MORPHO_GATE] build_calldata v5 error {borrower[:10]}: {e}")
            _gs("MORPHO_EXEC", "build_calldata_error", borrower, record, coll_sym,
                loan_sym, trigger_hf, t_wake, profit=est_profit)
            return False
    if not calldata:
        calldata = record.get("pre_calldata")
        if not calldata or safe_age(record.get("pre_calldata_at", 0.0), now=now, never=1e9) > _PRECALLDATA_MAX_AGE_SEC:
            try:
                calldata = adapter.build_liquidation(record, borrower)
            except Exception as e:
                print(f"[MORPHO_GATE] build_calldata error {borrower[:10]}: {e}")
                _gs("MORPHO_EXEC", "build_calldata_error", borrower, record, coll_sym,
                    loan_sym, trigger_hf, t_wake, profit=est_profit)
                return False
    if not calldata:
        _gs("MORPHO_EXEC", "no_calldata", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, profit=est_profit)
        return False
    _t_calldata = time.time()      # G3
    # BR16c: повторно — после confirm и сборки, ДО захвата и nonce (откатывать нечего).
    if _preconf_liq_skip("pre_sign", borrower, record, coll_sym, loan_sym,
                         trigger_hf, t_wake, onchain_hf, est_profit):
        return False
    if plan and plan.get("v5"):
        print(f"[MORPHO_V5] plan {borrower[:10]} {coll_sym}/{loan_sym} "
              f"seized=${plan['seized_usd']:,.0f}{' (partial)' if plan['depth_capped'] else ''} "
              f"repaid=${plan['repaid_usd']:,.0f} out≈${plan['expected_out_usd']:,.0f} "
              f"est=${est_profit:,.2f} gas={plan['gas_estimate']} legs=" + " | ".join(
                  f"{leg['amount'] / max(1, plan['seized']):.0%}:"
                  + ">".join(f"{h[2]}@{h[3]}:{h[0][:8]}" for h in leg["hops"])
                  for leg in plan["legs"]))

    if not try_claim(borrower):
        _gs("MORPHO_EXEC", "race_lost", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, profit=est_profit)
        return False
    nonce = _op_pool.allocate_nonce_for(operator)
    if nonce < 0:
        clear_execution(borrower)
        _gs("MORPHO_EXEC", "no_nonce", borrower, record, coll_sym, loan_sym,
            trigger_hf, t_wake, profit=est_profit)
        return False

    try:
        # C1: EIP-1559 type-2 + profit-пропорциональный tip. На Base порядок ВНУТРИ
        # блока/флешблока — по priority fee, а legacy-tx списывается по полному gasPrice
        # (поэтому старая модель упиралась в потолок ~$2.5 за файр). Под type-2 ставка
        # растёт вместе с призом, а незанятый headroom над baseFee не оплачивается.
        #
        # G5 (пролив 2026-09-02): ставка ограничивается балансом ЭТОГО оператора.
        # Под type-2 нода резервирует gasLimit × maxFeePerGas целиком, поэтому тонкий
        # кошелёк не «платит меньше», а НЕ ПОДПИСЫВАЕТ вообще: tx на $29.68 02.09 умерла
        # в `insufficient funds for gas` на операторе с 0.0004 ETH. Тот же пролив показал,
        # что порядок в блоке на Base ставку не покупает (наши 0.2205 gwei → idx 1103,
        # победитель 0.0029 gwei → idx 171), — значит урезать tip до подписуемого почти
        # ничего не стоит, а не отправить транзакцию стоит всей сделки.
        # H2-3 (разбор 2026-09-15): режим ставки решается ЗДЕСЬ, по зависимости файра.
        from cache.gas_cache import get_fire_fee_params_wei as _fire_fees
        _bal_wei = _op_pool.free_balance_wei(operator.address)       # LC (29.10): минус не севшие tx полосы
        _race, _tip_cap, _tip_why = _tip_mode(record, time.time(), borrower)
        _gas_limit, _exp_gas = v5_gas_for_plan(plan)
        fee_fields = _fire_fees(GAS_MULTIPLIER_ATTACK, est_profit_usd=est_profit,
                                gas_limit=_gas_limit, balance_wei=_bal_wei,
                                race=_race, tip_cap_wei=_tip_cap, expected_gas=_exp_gas)
        tx = {
            "to": target_addr, "data": calldata,
            "gas": _gas_limit,
            "nonce": nonce, "chainId": CHAIN_ID,
            **fee_fields,
        }
        if "maxFeePerGas" in fee_fields:
            tx["type"] = 2
        signed = operator.sign_transaction(tx)
        raw_tx = bytes(signed.raw_transaction)
        _t_sign = time.time()      # G3
        _op_pool.commit_spend(operator.address, nonce,
                              _gas_limit * int(fee_fields.get("maxFeePerGas", fee_fields.get("gasPrice", 0))))

        if config.SNIPER_DRY_RUN:
            _op_pool.reset_nonce_for(operator, nonce)
            clear_execution(borrower)
            _tip_gwei = fee_fields.get("maxPriorityFeePerGas", fee_fields.get("gasPrice", 0)) / 1e9
            print(f"[DRY_RUN] FIRE morpho {borrower[:10]}... hf={trigger_hf:.4f} "
                  f"({trigger_reason}) est_profit=${est_profit:.2f} "
                  f"tip={_tip_gwei:.6f}gwei [{_tip_why}] gas={_gas_limit} "
                  f"→ {target_addr[:10]}… [{EXEC_PATH_PROTOCOL_MORPHO}]")
            return True

        t_send = time.time()
        oracle_price_at_send = _engine_price_fn(coll_sym)
        liq_price_at_send = float(getattr(pos, "liq_price", 0.0) or 0.0)
        oracle_gate_ratio = (oracle_price_at_send / liq_price_at_send
                             if oracle_price_at_send and liq_price_at_send > 0 else None)
        liq_price_age_s = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now, never=0.0)

        await _fire_async_coro(
            raw_tx, borrower, est_profit, trigger_hf,
            t_send, t_wake, coll_symbol, debt_symbol,
            EXEC_PATH_PROTOCOL_MORPHO, 0.0, 0.0, nonce,
            oracle_price_at_send, liq_price_at_send, oracle_gate_ratio,
            debt_to_cover_usd=float(record.get("debt_usd", 0.0) or 0.0),
            liq_bonus=float(record.get("liq_bonus", 0.05) or 0.05),
            liq_price_age_s=liq_price_age_s,
            trigger_reason=trigger_reason,
            pre_event=False,
            operator_address=operator.address,
            # G3: реальные стадии пути — от момента, когда цена стала видна, до подписи.
            stages={
                "t_price_event": _price_event_ts(coll_sym, loan_sym),
                "t_wake": t_wake,
                "t_gate": _t_gate,
                "t_confirm_start": _t_confirm_start or None,
                "t_confirm_done": _t_confirm_done or None,
                "t_confirm_thread": _t_cq or None,
                "t_confirm_thread_done": _t_cr or None,
                "t_calldata": _t_calldata,
                "t_sign": _t_sign,
                "confirm_src": confirm_src,
                # H2-3: ставка и режим гонки — чтобы порядок в блоке разбирался по логу.
                "tip_gwei": fee_fields.get(
                    "maxPriorityFeePerGas", fee_fields.get("gasPrice", 0)) / 1e9,
                "tip_mode": _tip_why,
            },
        )
        # Readiness №10: ставка посчитана один раз, при подписи. Если её перебили, у нас
        # до этого фикса не было ни повторной отправки дороже, ни отмены — транзакция
        # доезжала до включения проигравшей и платила за газ полным путём. Задача одна,
        # фоновая, по умолчанию ВЫКЛЮЧЕНА (MORPHO_RBF_ENABLED) — включать после №2
        # (кошельки не могут подписать даже первую конкурентную ставку, не то что
        # поднятую) и по телеметрии первых боевых файров.
        if getattr(config, "MORPHO_RBF_ENABLED", False):
            from workers.morpho_rbf import schedule_replacement as _rbf
            from workers.sniper_broadcast import _do_broadcast_aio as _bcast
            asyncio.create_task(
                _rbf(operator=operator, nonce=nonce, tx=tx, borrower=borrower,
                     record=record, confirm_fn=_confirm_sync, est_profit=est_profit,
                     broadcast_fn=_bcast),
                name=f"morpho_rbf_{borrower[:8]}",
            )
        return True
    except Exception as e:
        print(f"[MORPHO_GATE] sign/fire error {borrower[:10]}: {e}")
        # E3: «insufficient funds for gas * price + value» прилетает именно сюда — под
        # type-2 нода резервирует gasLimit × maxFeePerGas, и тонкий оператор не подпишет
        # дорогой шанс. До P1-1 это был единственный print, теперь причина ложится в БД.
        _gs("MORPHO_EXEC", f"fire_error:{type(e).__name__}", borrower, record, coll_sym,
            loan_sym, trigger_hf, t_wake, profit=est_profit)
        if nonce >= 0:
            _op_pool.reset_nonce_for(operator, nonce)
        clear_execution(borrower)
        return False
