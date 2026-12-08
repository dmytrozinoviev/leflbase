"""SVR / DualAggregator predictive apply-fire scheduler.

Для Dual-фидов (WETH/WBTC/LINK/ARB/AAVE — `config.DUAL_AGGREGATOR_ASSETS`) Aave
читает primary-раунд оракула с задержкой `cutoffTime` (=30s, owner менял 10s→30s):
DualAggregator._getLatestRound() отдаёт свежий раунд msg.sender'у == Aave-прокси
(он же i_secondaryProxy) только когда `recordedTimestamp + cutoffTime < block.ts`.
Apply-транзакции НЕ существует — момент детерминирован: первый блок с
`ts > event_block_ts + cutoffTime`. 9% раундов разлочиваются досрочно (+1-3s)
через SVR `transmitSecondary` (Atlas FastLane OEV) → событие SecondaryRoundIdUpdated.

Прямые чтения агрегатора (наши getLogs/receipt/latestRoundData) видят свежий
раунд СРАЗУ → конкуренты, читающие так, стреляют на 30s раньше в not_liquidatable.
Единственное честное чтение применённой цены — AaveOracle.getAssetPrice (идёт
через Aave-прокси). Этот воркер:
  1. предсказывает apply_ts по формуле и в тесном окне поллит getAssetPrice;
  2. при смене применённой цены — сидит applied-store (Gate 12s PASS) + notify_update
     → scan_loop стреляет присайном в apply-блок, раньше всех, кто ждёт getAssetPrice;
  3. ловит досрочный unlock (SecondaryRoundIdUpdated) → немедленный поллинг;
  4. слушает CutoffTimeSet (owner может менять окно).

Gate 12s (sniper_gates) остаётся страховочной сеткой: даже если scheduler
промахнётся/рестартует, fire по непримененной цене не пройдёт.

См. docs/2026-06-12_SVR_DUAL_AGGREGATOR_MECHANICS.md.
"""
import asyncio as _aio
import json as _json
import time
import threading

from web3 import Web3

from services.url_mask import host_of as _host_of, mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
from services import base_time as _bt
import config
from services.confirm_verdict import note_head as _note_confirm_head
from cache.price_cache import (
    set_applied_oracle_price, notify_update, notify_attack_refresh, notify_oracle_event,
    set_applied_scheduler_heartbeat, mark_applied_uncertain, clear_applied_uncertain,
    set_apply_window, clear_apply_window, mark_svr_unlock,
    mark_svr_ahead, clear_svr_ahead,
    get_apply_window, get_applied_oracle_price, mark_svr_unlock_landed,
)
from core.kill_switch import KILL_EVENT
from workers import svr_shot as _svr_shot

# ── Топики событий DualAggregator (подтверждены keccak + on-chain 2026-06-12) ──
_ANSWER_UPDATED  = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
_SECONDARY_ROUND = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
_CUTOFF_SET      = "0xb24a681ce3399a408a89fd0c2b59dfc24bdad592b1c7ec7671cf060596c1c4d1"

_DEFAULT_CUTOFF_SEC    = float(getattr(config, "SVR_DEFAULT_CUTOFF_SEC", 30.0))
_POLL_LOGS_SEC         = 0.5    # частота getLogs-скана агрегаторов
_TIGHT_POLL_SEC        = 0.15   # частота getAssetPrice в тесном apply-окне (fallback если нет WS)
_TIGHT_WINDOW_LEAD     = 0.5    # за сколько до apply_ts начинаем тесный поллинг
_PENDING_GRACE         = 12.0   # сколько ждём ПОСЛЕ apply_ts прежде чем сдаться (Gate 12s покроет)
_GET_ASSET_PRICE_SELECTOR = "b3596f07"   # keccak4("getAssetPrice(address)")
# FIX-A (2026-06-14): warm-полл держит applied-store тёплым между апплаями (step-
# функция), чтобы Gate 12s не возвращал svr_applied_unknown в тихие окна.
_WARM_REFRESH_SEC      = 5.0    # частота warm-обновления applied-store (не-pending активы)
# FIX-B (2026-06-14): pre-warm liq_price/presign до apply_ts; period stats для hit-rate.
_PREWARM_LEAD          = 2.0    # за сколько до apply_ts будим attack_refresh (>tight lead)
_STATS_EMIT_SEC        = 300.0  # период лога _stats для замера hit-rate scheduler'а
# FIX-NEWHEADS (2026-06-25): newHeads WS тред детектирует apply в ≤1 блок (≤250ms).
_NEWHEADS_RECONNECT_SEC = 2.0   # пауза перед переподключением WS на ошибке

_AGG_ABI = [
    {"inputs": [], "name": "aggregator",
     "outputs": [{"name": "", "type": "address"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "typeAndVersion",
     "outputs": [{"name": "", "type": "string"}],
     "stateMutability": "view", "type": "function"},
]

_stats = {"scheduled": 0, "applied_fired": 0, "unlock_fired": 0, "timeouts": 0,
          "cutoff_changes": 0, "warm_refreshed": 0, "uncertain_windows": 0,
          "prewarms": 0, "nh_applied": 0, "nh_unlock": 0, "morpho_wakes": 0,
          # BR7: побудка Morpho относительно ts(N*) — в обоих состояниях флага. early — до
          # ts(N*)+LAG (на `latest` новой цены ещё нет), ok — после.
          "wake_early": 0, "wake_ok": 0,
          # BR19b: разлоки, увиденные во флешблоке (до запечатывания блока).
          "preconf_unlock": 0}
_applied_lag_ms: list = []        # BR7: обнаружение применения − ts(N*), последние 200


def _by_feed() -> bool:
    """BR7: применение — по фиду и номеру блока (SVR_APPLIED_BY_FEED)."""
    return bool(getattr(config, "SVR_APPLIED_BY_FEED", False))


def _latest_lag(n_star: int | None = None) -> float:
    """Когда `latest` отдаёт N*, относительно t(N*). n_star=None — по флешблокам, как было."""
    if n_star is not None and n_star >= _bt.denim_block():                      # С4b
        return float(getattr(config, "SVR_APPLY_LATEST_LAG_DENIM_SEC", 0.1))
    return float(getattr(config, "SVR_APPLY_LATEST_LAG_SEC", 0.3))


def _note_applied_lag(p: dict | None) -> None:
    t_star = (p or {}).get("t_star")
    if t_star:
        _applied_lag_ms.append((time.time() - t_star) * 1000.0)
        del _applied_lag_ms[:-200]


def _stats_line() -> dict:
    out = dict(_stats)
    out["by_feed"] = _by_feed()
    if _applied_lag_ms:
        _s = sorted(_applied_lag_ms)
        out["applied_lag_p50_ms"] = round(_s[len(_s) // 2])
    return out

# ── Пробуждение Morpho на SVR-разлоке (2026-09-01) ────────────────────────────
# Разбор ночи 30/31.08 (§14) показал: весь USD-периметр Morpho на Base читает SVR
# DualAggregator'ы, и новая цена НЕ существует для нас — ни на `latest`, ни на `pending` —
# пока Atlas не оплатит разлок (`SecondaryRoundIdUpdated`) или не пройдёт cutoff (10 с).
# Сегмент, который забирает Atlas ($4 903 за ночь), недостижим структурно И пуст
# экономически: солверу остаётся 8.6% премии, 91.3% уходит бидом.
#
# Реально доступен другой сегмент — тот, что берут ПОСЛЕ разлока ($305 за ту же ночь,
# девять чужих ботов). Момент разлока = момент, когда цена становится читаемой для всех,
# кто Atlas'у не платит. Для Morpho это ЕДИНСТВЕННЫЙ честный триггер, и здесь он
# превращается в наш: WS-подписка на SecondaryRoundIdUpdated уже была (FIX-SECONDARY-WS),
# но вела только в Aave-ветку (getAssetPrice), которой для cbXRP/cbADA/cbDOGE не существует.
#
# Заметьте, чего здесь НЕТ: попытки предсказать цену. Мы только БУДИМ гейт; авторитетом
# остаётся ончейн-confirm, который в этот момент уже видит применённую цену.
_MORPHO_ACTIVE = "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])
_MORPHO_WAKE_DEDUP_SEC = 1.0
_morpho_woken: dict = {}          # asset → (round, ts)
_agg_siblings: dict = {}          # agg_lower → [все символы, которые читают этот фид]


def _siblings_of(asset: str) -> list:
    """Все символы, оценивающиеся тем же агрегатором, что и `asset` (включая его)."""
    for assets in _agg_siblings.values():
        if asset in assets:
            return assets
    return [asset]


def _set_applied(asset: str, price: float) -> None:
    """SIB (30.10): под фидом (BR7) «применено» — цена агрегатора, одна на всех его соседей.
    Раньше писалась только символу из agg_to_asset (последний в переборе frozenset — порядок
    меняется от рестарта к рестарту), а «впереди» ставилось всем: после рестарта 09:00 cbBTC
    держал якорь $78.3k с пре-сида, HF cbBTC/USDC занижен на 1.2–1.5% → фантомные «Наш раунд»
    tBTC на $9–46k. Без фида (AaveOracle.getAssetPrice по токену) — только сам актив, как было."""
    for _sib in (_siblings_of(asset) if _by_feed() else [asset]):
        set_applied_oracle_price(_sib, price)


def _clear_ahead(asset: str, rnd: int = 0) -> None:
    """BR12 (F13): раунд применён в оракуле — кэш цены и оракул рынка снова совпадают."""
    for _sib in _siblings_of(asset):
        clear_svr_ahead(_sib, rnd)


def _wake_morpho(asset: str, rnd: int, reason: str, t_star: float | None = None) -> None:
    """Разлок/cutoff по `asset` → немедленно пере-оценить его Morpho-позиции.

    Дедуп по (asset, round): WS-путь и getLogs-путь видят ОДИН и тот же разлок, а
    cutoff-ветка может совпасть с ним же — будить трижды незачем.

    BR7: `t_star` = ts(N*) раунда → в строке `vs_N*` и счётчики wake_early/wake_ok (кроме
    разлоков: цена Atlas приходит до N* штатно)."""
    if not (_MORPHO_ACTIVE and getattr(config, "SVR_MORPHO_WAKE", True)):
        return
    now = time.time()
    prev = _morpho_woken.get(asset)
    if prev and prev[0] == rnd and now - prev[1] < _MORPHO_WAKE_DEDUP_SEC:
        return
    syms = _siblings_of(asset)
    for sym in syms:
        _morpho_woken[sym] = (rnd, now)
    try:
        for sym in syms:
            notify_oracle_event(sym)   # быстрый preconf-путь (F4) — читает morpho_watchlist
            notify_update(sym)         # + основной scan_loop, страховкой
    except Exception:
        return
    _stats["morpho_wakes"] += 1
    try:
        from services import sniper_liveness as _lv
        _lv.note_wake()                # LV: сторож ждёт прохода отбора кандидатов после пробуждения
    except Exception:
        pass
    _vs = ""
    if t_star:
        _d = now - float(t_star)
        _vs = f" vs_N*={_d:+.2f}s"
        if not reason.startswith("unlock"):
            _n = _bt.denim_block() if float(t_star) >= _bt.t(_bt.denim_block()) else None
            _stats["wake_early" if _d < _latest_lag(_n) else "wake_ok"] += 1
    print(f"[SVR_SCHED] MORPHO_WAKE {'+'.join(syms)} round={rnd} via={reason}{_vs}")


def _make_w3(url: str) -> Web3:
    # BR2b (F9): фабрика — без повторов web3 под WEB3_NO_RETRY; ротация по _url_idx своя.
    from services.web3_factory import make_w3
    return make_w3(url, timeout=3)


# R6 RPC-ревизии (2026-09-27, docs/2026-09-27_RPC_REVISION.md §1.5): было
# [RPC_NATIVE, RPC_WARM, RPC_LAVA, RPC_TENDERLY] — base.org головой, ~4 req/s постоянного
# фона (getLogs+blockNumber раз в 0.5 с, getAssetPrice раз в 0.15 с в окне) в тот же лимит,
# что у mainnet-preconf. RPC_WARM = Tenderly (дубль), Lava пуст с 28.08.
# Голова — blastapi, а не publicnode (как было в плане). Замер с прода 27.09: publicnode
# под 4 Гц — 429 на 170-й с и «block range extends beyond current head» (реплики расходятся;
# под одним SVR-темпом 2 Гц — 3 таких за 5 мин). blastapi под лупом (4 Гц) и SVR (2 Гц)
# ОДНОВРЕМЕННО, 5 мин — 3194/3194. Потолок getLogs 10 блоков, окно скана здесь ≤9
# (после ошибки — head-8).
def _svr_http_urls() -> list[str]:
    seq = [getattr(config, "RPC_BLASTAPI", ""), getattr(config, "RPC_PUBLICNODE", ""),
           getattr(config, "RPC_TENDERLY", ""), getattr(config, "RPC_WARM", ""),
           getattr(config, "RPC_NATIVE", "")]
    out: list[str] = []
    for u in seq:
        if u and u not in out:
            out.append(u)
    return out


# Сидя не на голове — раз в столько секунд возвращаемся на [0] (иначе, уйдя по 429 на
# base.org, планировщик оставался бы там до следующего отказа).
_HEAD_RETRY_SEC = 60.0


def _is_rate_limited(e: Exception) -> bool:
    es = str(e)
    return "429" in es or "Too Many" in es


def _bootstrap(w3: Web3, skip: set | None = None):
    """proxy(config) → aggregator() → verify DualAggregator → стартовый cutoff.

    Возвращает (agg_addr_lower → asset, asset → token_addr, asset → cutoff_sec,
    agg_addresses_checksum, hard_skip). Не-Dual / не-резолвящиеся фиды дропаются
    (защита от смены типа фида).

    `skip` — уже разрешённые на прошлой попытке символы (повторно не дёргаем).
    `hard_skip` — символы с окончательным решением (нет фида/токена в конфиге либо
    агрегатор не Dual). Отличать их от временных RPC-сбоев обязательно: иначе ретрай
    вызывающего либо крутится впустую, либо — как было до 2026-09-01 — обрывается на
    ПЕРВОМ разрешившемся фиде и теряет остальные (живой случай: 429 от base.org на
    старте → поднялся один SOL из восьми)."""
    skip = skip or set()
    hard_skip: set = set()
    dual = getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset())
    feeds = getattr(config, "CHAINLINK_FEEDS", {})
    token_of = {}
    for _a, _i in {**getattr(config, "COLLATERAL_WHITELIST", {}),
                   **getattr(config, "DEBT_TOKENS", {})}.items():
        _s = (_i or {}).get("symbol")
        if _s and _s not in token_of:
            token_of[_s] = _a

    agg_to_asset, asset_token, asset_cutoff = {}, {}, {}
    _limited = False   # R6: узел ответил 429 — RPC до конца попытки не дёргаем
    for asset in dual:
        if asset in skip:
            continue
        proxy = feeds.get(asset)
        token = token_of.get(asset)
        if not proxy or not token:
            print(f"[SVR_SCHED] skip {asset}: no proxy/token in config")
            hard_skip.add(asset)
            continue
        if _limited:
            continue   # дочитаем на следующей попытке, уже на другом URL
        try:
            c = w3.eth.contract(address=Web3.to_checksum_address(proxy), abi=_AGG_ABI)
            agg = c.functions.aggregator().call()
            # 🔴 Провал ВЫЗОВА и ответ «не Dual» — разные вещи, и раньше они были
            # неразличимы: `except: pass` оставлял tv="" , после чего проверка
            # `"DualAggregator" not in ""` объявляла фид не-Dual НАВСЕГДА. На проде
            # 2026-09-01 это дало `skip cbXRP: not DualAggregator ('')` из-за обычного
            # 429 — то есть тихую потерю подписки на разлоки самого доходного рынка
            # ночи. tv=None → повторим на следующей попытке; строка без DualAggregator
            # → приговор.
            tv = None
            try:
                tv = w3.eth.contract(address=agg, abi=_AGG_ABI).functions.typeAndVersion().call()
            except Exception as _tve:
                print(f"[SVR_SCHED] {asset}: typeAndVersion недоступен ({str(_tve)[:60]}) "
                      f"→ повтор на следующей попытке")
                continue
            if "DualAggregator" not in (tv or ""):
                print(f"[SVR_SCHED] skip {asset}: aggregator {agg[:10]} not DualAggregator ({tv!r})")
                hard_skip.add(asset)
                continue
            # cbBTC и tBTC читают ОДИН агрегатор (0xe5ec87a3) — словарь agg→asset
            # оставил бы из них одного, и разлок будил бы только его. Соседей держим
            # отдельно, чтобы разбудить ВСЕ рынки, которые этот фид оценивает.
            _sib = _agg_siblings.setdefault(agg.lower(), [])
            if asset not in _sib:
                _sib.append(asset)
            agg_to_asset[agg.lower()] = asset
            asset_token[asset] = token
            # BR6: cutoff у агрегаторов разный (ZEC/USD применяет раунд в следующем блоке, XRP —
            # через 6), геттера нет — замер по истории в config.SVR_CUTOFF_SEC_BY_ASSET.
            asset_cutoff[asset] = (_read_cutoff(w3, agg)
                                   or (getattr(config, "SVR_CUTOFF_SEC_BY_ASSET", {}) or {}).get(asset)
                                   or _DEFAULT_CUTOFF_SEC)
            _svr_shot.set_cutoff(asset, asset_cutoff[asset])      # B4a
            print(f"[SVR_SCHED] {asset}: agg={agg[:10]} cutoff={asset_cutoff[asset]:.0f}s")
        except Exception as e:
            print(f"[SVR_SCHED] bootstrap {asset} failed: {str(e)[:120]}")
            # R6: 429 = лимит узла, а не фида. Остальные фиды на том же узле упадут так же
            # (27.09 на каждом старте: 7× `bootstrap … failed: 429`) — RPC до конца попытки
            # не дёргаем (конфиг-проверки hard_skip идут дальше), вызывающий ротирует URL и
            # дочитает недостающие на следующей попытке.
            if _is_rate_limited(e) and not _limited:
                _limited = True
                print(f"[SVR_SCHED] bootstrap: 429 — RPC до конца попытки пропускаем, ротация URL")
    agg_cs = [Web3.to_checksum_address(a) for a in agg_to_asset]
    return agg_to_asset, asset_token, asset_cutoff, agg_cs, hard_skip


def _read_cutoff(w3: Web3, agg_addr: str) -> float | None:
    """Последний CutoffTimeSet(uint32) по агрегатору → seconds. None если нет логов."""
    try:
        head = w3.eth.block_number
        # Окно ограничено намеренно: 9M блоков — это запрос, который бесплатная нода
        # отклоняет, а на Base `CutoffTimeSet` на этих агрегаторах не эмитился НИ РАЗУ
        # (0 логов, замер 2026-09-01), т.е. дефолт и есть правда. Если cutoff когда-нибудь
        # поменяют, живой обработчик _CUTOFF_SET в основном getLogs-цикле поймает это
        # в реальном времени — этот бутстрап нужен только для холодного старта.
        _look = int(getattr(config, "SVR_CUTOFF_LOOKBACK_BLOCKS", 200_000))
        logs = w3.eth.get_logs({
            "fromBlock": max(0, head - _look), "toBlock": "latest",
            "address": Web3.to_checksum_address(agg_addr), "topics": [_CUTOFF_SET],
        })
        if logs:
            data = logs[-1]["data"]
            raw = data if isinstance(data, bytes) else bytes.fromhex(data[2:])
            return float(int.from_bytes(raw, "big"))
    except Exception:
        pass
    return None


def _get_applied_price(w3: Web3, oracle_addr: str, token_addr: str) -> float | None:
    """AaveOracle.getAssetPrice(token) → USD (8 dec). Идёт через Aave-прокси —
    отражает SVR apply-задержку (ground truth)."""
    try:
        data = "0x" + _GET_ASSET_PRICE_SELECTOR + token_addr[2:].lower().zfill(64)
        res = w3.eth.call({"to": Web3.to_checksum_address(oracle_addr), "data": data})
        if res and len(res) >= 32:
            p = int.from_bytes(res[:32], "big") / 1e8
            return p if p > 0 else None
    except Exception:
        return None
    return None


def _nh_due(pending: dict, asset_token: dict, now: float, head: int = 0) -> list:
    """newHeads: [(asset, baseline)] созревших pending. Созрел — запечатан блок N* (BR7, номер из
    заголовка) или наступил detect_ts (как было: apply_ts − 0.5 с; разлок — сразу).
    snapshot через list() — GIL-safe в CPython при concurrent pop()."""
    return [
        (a, p.get("baseline"))
        for a, p in list(pending.items())
        if a in asset_token and (
            (head and p.get("n_star") and head >= p["n_star"])
            or now >= p.get("detect_ts", p.get("apply_ts", 0) - _TIGHT_WINDOW_LEAD))
    ]


_LATEST_ROUND_SELECTOR = "feaf968c"   # AggregatorV3.latestRoundData()


def _get_feed_answer(w3: Web3, asset: str) -> tuple[int, float] | None:
    """BR7: (раунд агрегатора, цена) прокси фида на `latest` — то, что читают оракулы Morpho.
    До применения DualAggregator отдаёт через прокси прошлый раунд. Раунд прокси —
    phaseId<<64 | раунд агрегатора; младшие 64 бита сравнимы с roundId из AnswerUpdated."""
    feed = (getattr(config, "CHAINLINK_FEEDS", {}) or {}).get(asset)
    if not feed:
        return None
    try:
        res = w3.eth.call({"to": Web3.to_checksum_address(feed), "data": "0x" + _LATEST_ROUND_SELECTOR})
        if res and len(res) >= 64:
            rid = int.from_bytes(res[0:32], "big") & ((1 << 64) - 1)
            ans = int.from_bytes(res[32:64], "big", signed=True)
            if ans > 0:
                return rid, ans / config.chainlink_scale(asset)
    except Exception:
        return None
    return None


def _read_applied(w3: Web3, oracle_addr: str, asset: str, token: str) -> float | None:
    """Применённая цена: фид (BR7) или AaveOracle (как было)."""
    if _by_feed():
        r = _get_feed_answer(w3, asset)
        return r[1] if r else None
    return _get_applied_price(w3, oracle_addr, token)


def _is_applied(w3: Web3, oracle_addr: str, asset: str, token: str,
                p: dict | None) -> tuple[bool, float | None]:
    """(применён ли раунд pending `p`, цена). BR7 — по номеру раунда фида (равная цена соседних
    раундов не прячет применение); раунд неизвестен (разлок без AnswerUpdated) — по смене цены."""
    p = p or {}
    if _by_feed():
        r = _get_feed_answer(w3, asset)
        if r is None:
            return False, None
        rid, price = r
        want = int(p.get("round") or 0)
        if want:
            return rid >= want, price
        base = p.get("baseline")
        return (base is None or price != base), price
    price = _get_applied_price(w3, oracle_addr, token)
    if price is None:
        return False, None
    base = p.get("baseline")
    return (base is None or price != base), price


async def _await_sub_id(ws, req_id: int, timeout: float = 5.0) -> str:
    """Ждёт ответ ровно на eth_subscribe с `id == req_id` → id подписки.

    FIX-SVR-SUB-ID (2026-09-27): раньше брали ПЕРВЫЙ кадр после send. Вторая
    подписка (logs) шлётся, когда newHeads уже активна, и её ответ может обогнать
    уведомление о новом блоке — тогда `result` пуст, подписка «armed» с id="",
    а все SecondaryRoundIdUpdated молча отбрасываются. Lightsail 27.09 07:11–10:xx:
    nh_unlock=0 при 11 разлоках, фора WS над getLogs (4–7 с) потеряна.
    Ошибка провайдера или пустой id → исключение, а не тихая пустая подписка.
    """
    loop = _aio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        left = deadline - loop.time()
        if left <= 0:
            raise TimeoutError(f"no eth_subscribe reply for id={req_id}")
        try:
            msg = _json.loads(await _aio.wait_for(ws.recv(), timeout=left))
        except _aio.TimeoutError:
            raise TimeoutError(f"no eth_subscribe reply for id={req_id}") from None
        if not isinstance(msg, dict) or msg.get("id") != req_id:
            continue  # уведомление другой подписки — пропускаем
        if msg.get("error"):
            raise RuntimeError(f"eth_subscribe id={req_id} error: {msg['error']}")
        sub = msg.get("result")
        if not isinstance(sub, str) or not sub:
            raise RuntimeError(f"eth_subscribe id={req_id} empty result: {msg!r:.120}")
        return sub


def _newheads_apply_loop(
    pending: dict,
    oracle_addr: str,
    asset_token: dict,
    lst_tokens: dict,
    ws_urls: list[str],
    agg_cs: list | None = None,
    agg_to_asset: dict | None = None,
) -> None:
    """Background thread: newHeads WS → getAssetPrice на каждый блок Arbitrum.

    FIX-NEWHEADS (2026-06-25): основной цикл поллит getAssetPrice каждые 150ms
    (случайное смещение от apply-блока → 0-150ms latency). newHeads WS даёт нотификацию
    в ≤20ms после продакшена блока → eth_call немедленно → детектируем apply в первом
    блоке (≤250ms), не в случайном тике.

    FIX-SECONDARY-WS (2026-06-26): параллельная WS-подписка на SecondaryRoundIdUpdated
    (досрочный unlock через Atlas FastLane OEV). getLogs-поллинг (0.5s) давал лаг
    0–500ms — за это время конкурент с WS-подпиской уже выигрывал ликвидацию.
    При получении SecondaryRoundIdUpdated через WS: немедленный getAssetPrice + fire.

    Параллелен основному поллингу (тот остаётся страховкой при WS-сбое).
    Только читает pending (snapshot через list — GIL-safe в CPython); cleanup за main.
    Все getAssetPrice-вызовы идут через run_in_executor — не блокируют event loop.
    """
    try:
        import websockets as _wsl
    except ImportError:
        print("[SVR_SCHED] newHeads thread: websockets unavailable — exit")
        return

    # R6: getAssetPrice раз в 0.15 с в тесном окне шёл в RPC_NATIVE (base.org) — в лимит
    # mainnet-preconf ровно в секунду apply. Тот же порядок, что у основного цикла.
    w3_nh = _make_w3((_svr_http_urls() or [getattr(config, "RPC_WARM", "")])[0])
    _agg_cs_ws = list(agg_cs) if agg_cs else []
    _agg2asset  = dict(agg_to_asset) if agg_to_asset else {}

    async def _check_one(loop: _aio.AbstractEventLoop, asset: str, baseline) -> None:
        """getAssetPrice для одного asset; при смене цены — update store + wake."""
        if _by_feed():
            # BR7: раунд фида ≥ нашего → цена в блоке, который `latest` уже отдаёт.
            p = pending.get(asset)
            if not p or p.get("_applied"):
                return
            ok, p_new = await loop.run_in_executor(
                None, _is_applied, w3_nh, oracle_addr, asset, asset_token[asset], p
            )
            if not ok or p.get("_applied"):
                return
            p["_applied"] = True
            _note_applied_lag(p)
            _set_applied(asset, p_new)
            _clear_ahead(asset, int(p.get("round") or 0))   # BR12
            clear_applied_uncertain(asset)
            clear_apply_window(asset)
            _stats["nh_applied"] += 1
            print(f"[SVR_SCHED] APPLIED(nh) {asset} ${p_new:.4f} round={p.get('round', 0)} "
                  f"N*={p.get('n_star')} → wake")
            _wake_morpho(asset, p.get("round", 0), "applied-nh", p.get("t_star"))
            return
        p_new = await loop.run_in_executor(
            None, _get_applied_price, w3_nh, oracle_addr, asset_token[asset]
        )
        if p_new is None or p_new == baseline:
            return
        _set_applied(asset, p_new)
        _clear_ahead(asset)                                  # BR12
        clear_applied_uncertain(asset)
        notify_update(asset)
        _stats["nh_applied"] += 1
        print(f"[SVR_SCHED] APPLIED(nh) {asset} ${p_new:.4f} → store+wake")
        # LST-композиты флипаются в том же apply-блоке что и WETH
        if asset == "WETH" and lst_tokens:
            lst_syms = list(lst_tokens.keys())
            lst_toks = list(lst_tokens.values())
            lst_prices = await _aio.gather(*(
                loop.run_in_executor(None, _get_applied_price, w3_nh, oracle_addr, t)
                for t in lst_toks
            ))
            for sym, lp in zip(lst_syms, lst_prices):
                if lp and lp > 0:
                    set_applied_oracle_price(sym, lp)
                    clear_applied_uncertain(sym)
                    notify_update(sym)

    # SNH (13.11): newHeads шёл своим WS (drpc public + zan) — ≈430k сообщений/сут на блоках 0.2 с выжгли кредиты zan,
    # drpc резал подписку лимитом: 60–90 обрывов/10 мин весь день. Головы теперь из потока Denim (3 полосы, HJ/HJ2
    # проверки цепи); свой WS — только logs SecondaryRound (редкие кадры). Откат: SVR_NH_FROM_DENIM=0.
    _from_denim = bool(getattr(config, "SVR_NH_FROM_DENIM", True))

    async def _on_head_num(loop: _aio.AbstractEventLoop, head_num: int) -> None:
        """Новый блок → проверить созревшие pending (общий путь WS-newHeads и потока Denim)."""
        now = time.time()
        _nh_num = 0
        if _by_feed():
            _nh_num = head_num or 0                  # BR7: созрел = запечатан блок N* (номер из заголовка)
            if _nh_num:
                _note_confirm_head(_nh_num)
        tight = _nh_due(pending, asset_token, now, _nh_num)
        if tight:
            await _aio.gather(*(_check_one(loop, a, b) for a, b in tight))

    async def _heads_from_denim(loop: _aio.AbstractEventLoop, q: "_aio.Queue") -> None:
        stale_sec = float(getattr(config, "SVR_NH_DENIM_STALE_SEC", 5.0))
        warned_at = 0.0
        while not KILL_EVENT.is_set():
            try:
                n = await _aio.wait_for(q.get(), timeout=stale_sec)
            except _aio.TimeoutError:
                if time.monotonic() - warned_at >= 60.0:
                    warned_at = time.monotonic()
                    print(f"[SVR_SCHED] ⚠️ SNH: поток Denim без новых голов {stale_sec:.0f} с — проверки по блоку "
                          f"стоят, страхует основной цикл (getLogs + опрос цены)")
                continue
            try:
                await _on_head_num(loop, n)
            except Exception as e:
                print(f"[SVR_SCHED] SNH head {n} error: {type(e).__name__}: {_mask_urls(e)[:100]}")

    async def _run() -> None:
        loop = _aio.get_running_loop()
        if _from_denim:
            from services import denim_feed as _dn
            _hq: _aio.Queue = _aio.Queue(maxsize=256)

            def _put(n: int) -> None:
                if _hq.full():
                    try:
                        _hq.get_nowait()             # отстали — старую голову долой, порядок сохраняется
                    except _aio.QueueEmpty:
                        pass
                _hq.put_nowait(n)

            def _on_denim_head(n: int) -> None:      # поток Denim → наш event loop, без ожидания
                try:
                    loop.call_soon_threadsafe(_put, n)
                except RuntimeError:
                    pass

            _dn.add_head_listener(_on_denim_head)
            _aio.create_task(_heads_from_denim(loop, _hq))
            print(f"[SVR_SCHED] SNH: newHeads ← поток Denim; свой WS — только SecondaryRound "
                  f"({len(_agg_cs_ws)} aggs)")
            if not _agg_cs_ws:
                while not KILL_EVENT.is_set():
                    await _aio.sleep(1.0)
                return
        _idx = 0
        # Сколько кандидатов подряд не дали unlock-подписку. Пока < len(ws_urls) —
        # ротируем дальше; когда не дал никто — остаёмся на newHeads без неё
        # (getLogs-цикл страхует), чтобы не потерять ещё и newHeads.
        _unlock_fail_streak = 0
        while not KILL_EVENT.is_set():
            _url = ws_urls[_idx % len(ws_urls)]
            try:
                async with _wsl.connect(
                    _url,
                    ping_interval=20,
                    ping_timeout=10,
                    max_size=2 ** 20,
                ) as ws:
                    from services import ws_chain as _wc
                    if _wc.enabled():
                        await _wc.check_async(ws)   # HJ2 (13.11): чужая цепь → исключение → ротация
                    # Подписка 1: newHeads (SNH: при головах из Denim — не нужна)
                    if not _from_denim:
                        await ws.send(_json.dumps({
                            "jsonrpc": "2.0", "id": 1,
                            "method": "eth_subscribe", "params": ["newHeads"],
                        }))
                        _sub_newheads = await _await_sub_id(ws, 1)
                        print(f"[SVR_SCHED] newHeads WS armed [{_idx % len(ws_urls)}] ({_host_of(_url)})")

                    # Подписка 2: SecondaryRoundIdUpdated — досрочный unlock через Atlas OEV.
                    # Лаг getLogs (0-500ms) → WS (<20ms). Fallback: main getLogs-loop.
                    _sub_unlock = ""
                    if _agg_cs_ws:
                        try:
                            await ws.send(_json.dumps({
                                "jsonrpc": "2.0", "id": 2,
                                "method": "eth_subscribe",
                                "params": ["logs", {
                                    "address": _agg_cs_ws,
                                    "topics":  [_SECONDARY_ROUND],
                                }],
                            }))
                            _sub_unlock = await _await_sub_id(ws, 2)
                            _unlock_fail_streak = 0
                            print(f"[SVR_SCHED] SecondaryRound WS armed "
                                  f"({len(_agg_cs_ws)} aggs, sub={_sub_unlock[:10]}…)")
                        except Exception as _e2:
                            _unlock_fail_streak += 1
                            if _from_denim or _unlock_fail_streak < len(ws_urls):
                                raise RuntimeError(f"SecondaryRound WS sub failed: {_e2}") from _e2
                            print(f"[SVR_SCHED] SecondaryRound WS sub failed on all "
                                  f"{len(ws_urls)} candidates ({_e2}) — getLogs fallback active")
                            _unlock_fail_streak = 0

                    while not KILL_EVENT.is_set():
                        try:
                            raw = await _aio.wait_for(ws.recv(), timeout=30.0)
                        except _aio.TimeoutError:
                            if _from_denim:
                                continue   # SNH: logs-only — тишина норма, мёртвый сокет поймает ping (20+10 с)
                            _idx += 1  # stale connection → reconnect on next candidate
                            break

                        try:
                            msg = _json.loads(raw)
                        except Exception:
                            continue

                        params = msg.get("params") or {}
                        sub_id = params.get("subscription", "")
                        result = params.get("result") or {}

                        # ── SecondaryRoundIdUpdated: досрочный unlock ──────────────────
                        if _sub_unlock and sub_id == _sub_unlock:
                            addr_lower = (result.get("address") or "").lower()
                            asset = _agg2asset.get(addr_lower)
                            if not asset or asset not in asset_token:
                                continue
                            p = pending.get(asset)
                            baseline = p.get("baseline") if p else None
                            if p:
                                p["apply_ts"] = time.time()
                                p["detect_ts"] = p["apply_ts"]   # BR7: читать фид сразу
                                p["is_unlock"] = True
                                # FIX-SVR-APPLY-WINDOW: досрочный unlock сдвигает
                                # момент применения на «сейчас» — окно обязано
                                # переехать, иначе Gate 12s ждёт исходный apply_ts.
                                set_apply_window(asset, p["apply_ts"],
                                                 p.get("round_price", 0.0), p.get("round", 0))
                            else:
                                # AnswerUpdated мог прийти во время переподключения
                                pending[asset] = {
                                    "round": 0, "apply_ts": time.time(),
                                    "baseline": None, "registered": time.time(),
                                    "is_unlock": True,
                                }
                            _stats["nh_unlock"] += 1
                            print(f"[SVR_SCHED] UNLOCK(nh-ws) {asset} → immediate apply check")
                            # Быстрее Aave-ветки на целый eth_call: WS-кадр уже говорит,
                            # что цена применена — Morpho достаточно этого факта.
                            _wake_morpho(asset, (pending.get(asset) or {}).get("round", 0),
                                         "unlock-ws")
                            _aio.create_task(_check_one(loop, asset, baseline))
                            continue

                        # ── newHeads: проверяем созревшие pending ──────────────────────
                        if _from_denim:
                            continue                     # SNH: головы — из потока Denim
                        try:
                            _hn = int(result.get("number") or "0x0", 16)
                        except (TypeError, ValueError):
                            _hn = 0
                        await _on_head_num(loop, _hn)

            except Exception as _e:
                if KILL_EVENT.is_set():
                    return
                print(f"[SVR_SCHED] newHeads WS [{_idx % len(ws_urls)}] ({_host_of(_url)}) failed: "
                      f"{_mask_urls(_e)[:120]} — rotating")
                _idx += 1
                await _aio.sleep(_NEWHEADS_RECONNECT_SEC)

    _aio.run(_run())


def svr_apply_scheduler():
    if not getattr(config, "SVR_APPLY_SCHEDULER_ENABLED", True):
        print("[SVR_SCHED] disabled (SVR_APPLY_SCHEDULER_ENABLED=False)")
        return
    oracle_addr = getattr(config, "AAVE_ORACLE_ADDRESS", "")
    if not oracle_addr:
        print("[SVR_SCHED] disabled: AAVE_ORACLE_ADDRESS not set")
        return

    # RPC_COLD_BACKUP (Alchemy) намеренно убран: SVR поллит 2 req/s eth_getLogs + eth_blockNumber
    # постоянно → Alchemy хлебал 14k+ calls/h при ротации. Lava и arb1 бесплатны и покрывают нас.
    _urls = _svr_http_urls()
    _url_idx = 0
    _rotated_at = time.time()
    w3 = _make_w3(_urls[0])

    def _host(u: str) -> str:
        return u.split("//")[-1].split("/")[0]

    def _rotate(reason: str, to: int | None = None):
        nonlocal _url_idx, w3, _rotated_at
        _url_idx = (_url_idx + 1) % len(_urls) if to is None else to
        _rotated_at = time.time()
        w3 = _make_w3(_urls[_url_idx])
        print(f"[SVR_SCHED] rotate → [{_url_idx}] {_host(_urls[_url_idx])} ({reason})")

    # FIX-PRESEED (2026-06-26): быстрый прогрев applied-store ДО полного bootstrap.
    # _bootstrap() может занять 30-60s (10 попыток × 3s sleep). Всё это время
    # applied_scheduler_alive=False → Gate 12s: svr_applied_unknown для всех SVR-активов.
    # oracle_addr уже известен — достаточно AaveOracle.getAssetPrice(), aggregator не нужен.
    # Прогреваем store + ставим heartbeat до начала bootstrap, чтобы Gate 12s не видел пустоту.
    _preseed_tok_map: dict[str, str] = {}
    for _pa, _pi in {**getattr(config, "COLLATERAL_WHITELIST", {}),
                     **getattr(config, "DEBT_TOKENS", {})}.items():
        _ps = (_pi or {}).get("symbol")
        if _ps and _ps not in _preseed_tok_map:
            _preseed_tok_map[_ps] = _pa
    _svr_all = getattr(config, "SVR_AFFECTED_ASSETS",
                       frozenset({"WETH", "WBTC", "LINK", "ARB", "AAVE",
                                  "weETH", "wstETH", "rETH"}))
    _preseed_ok = 0
    if _by_feed():
        # BR7: LST-композиты — понятие AaveOracle; у фида их нет.
        _svr_all = [a for a in _svr_all if a in getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset())]
    for _ps_sym in _svr_all:
        _ps_tok = _preseed_tok_map.get(_ps_sym)
        if not _ps_tok:
            continue
        try:
            _ps_p = _read_applied(w3, oracle_addr, _ps_sym, _ps_tok)
            if _ps_p:
                set_applied_oracle_price(_ps_sym, _ps_p)
                _preseed_ok += 1
        except Exception:
            pass
    set_applied_scheduler_heartbeat()
    print(f"[SVR_SCHED] pre-seed: {_preseed_ok}/{len(_svr_all)} SVR assets seeded → heartbeat before bootstrap")

    # Bootstrap с ретраями. НАКАПЛИВАЕМ результат и ротируем RPC, пока не соберём весь
    # набор: до 2026-09-01 цикл выходил по `if agg_to_asset` — первого же разрешившегося
    # фида хватало, чтобы «успешно» завершиться. На проде это дало ровно один SOL из
    # восьми (429 от base.org на старте), т.е. подписку на разлоки шести из семи рынков
    # мы бы молча потеряли — ту самую, ради которой всё и делается.
    agg_to_asset: dict = {}
    asset_token: dict = {}
    asset_cutoff: dict = {}
    _hard_skip: set = set()
    _expected = {a for a in getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset())
                 if getattr(config, "CHAINLINK_FEEDS", {}).get(a)}
    for _attempt in range(10):
        if KILL_EVENT.is_set():
            return
        try:
            _a2a, _tok, _cut, _cs, _hs = _bootstrap(w3, skip=set(asset_token) | _hard_skip)
            agg_to_asset.update(_a2a)
            asset_token.update(_tok)
            asset_cutoff.update(_cut)
            _hard_skip |= _hs
        except Exception as e:
            print(f"[SVR_SCHED] bootstrap attempt {_attempt} err: {e}")
        _missing = _expected - set(asset_token) - _hard_skip
        if not _missing:
            break
        _rotate(f"bootstrap missing {sorted(_missing)}")
        time.sleep(1.5)
    agg_cs = [Web3.to_checksum_address(a) for a in agg_to_asset]
    if not agg_to_asset:
        print("[SVR_SCHED] no Dual aggregators resolved — scheduler idle")
        return
    _still = _expected - set(asset_token) - _hard_skip
    print(f"[SVR_SCHED] armed: {len(agg_to_asset)} Dual feeds "
          f"({', '.join(sorted(asset_token))}), poll={_POLL_LOGS_SEC}s"
          + (f" | 🔴 НЕ разрешены: {sorted(_still)} — разлоки по ним НЕ видим"
             if _still else ""))

    # FIX-SVR-LST-COMPOSITE: LST-композиты — перемещено ВЫШЕ seed-цикла (FIX-LST-SEED).
    _token_of: dict[str, str] = {}
    for _a, _i in {**getattr(config, "COLLATERAL_WHITELIST", {}),
                   **getattr(config, "DEBT_TOKENS", {})}.items():
        _s = (_i or {}).get("symbol")
        if _s and _s not in _token_of:
            _token_of[_s] = _a
    _lst_tokens: dict[str, str] = {
        _s: _token_of[_s] for _s in ("weETH", "wstETH", "rETH") if _s in _token_of
    }
    if _by_feed():
        _lst_tokens = {}   # BR7: LST-композиты — только AaveOracle; Morpho их не читает
    print(f"[SVR_SCHED] applied source: "
          f"{'feed latestRoundData + block N* (BR7)' if _by_feed() else 'AaveOracle.getAssetPrice'}")

    # FIX-A: сразу сеем applied-store текущей on-chain ценой — иначе до первого
    # apply-события (до ~30s) Gate 12s видит пустой store → svr_applied_unknown.
    # FIX-LST-SEED (2026-06-26): _lst_tokens теперь определён выше, поэтому weETH/wstETH/rETH
    # сидируются здесь же — ранее пропускались (~5s окно svr_applied_unknown после bootstrap).
    for _seed_a, _seed_tok in {**asset_token, **_lst_tokens}.items():
        _seed_p = _read_applied(w3, oracle_addr, _seed_a, _seed_tok)
        if _seed_p:
            set_applied_oracle_price(_seed_a, _seed_p)

    last_round: dict[str, int] = {}            # asset → последний обработанный round
    pending: dict[str, dict] = {}              # asset → {round, apply_ts, baseline}
    block_ts_cache: dict[int, int] = {}
    last_scan_block = 0

    # FIX-NEWHEADS (2026-06-25): запускаем newHeads WS тред параллельно основному циклу.
    # pending передаётся по ссылке — тред видит реальное состояние в реальном времени.
    # FIX-NEWHEADS-COST (2026-08-15): newHeads пушит на КАЖДЫЙ блок Base (~43k/день),
    # в отличие от logs-подписок (event-filtered, редкие) — на Alchemy это ~3M CU/день
    # (см. feedback_flashblocks_ws_alchemy_cu_burn.md). Free WSS (drpc/Zan/Chainstack,
    # все подтверждены live 2026-08-11/12 под eth_subscribe) идут первыми в списке
    # кандидатов; Alchemy (WS_ORACLE) — последний резерв, если все free отвалились.
    _ws_urls_nh = [u for u in (
        getattr(config, "WS_ORACLE_FALLBACK", ""),
        getattr(config, "WSS_ZAN", ""),
        getattr(config, "WSS_CHAINSTACK", ""),
        # R4 (27.09): WS_ORACLE (Alchemy) убран — не используем.
        getattr(config, "WSS_EXEC", ""),
        getattr(config, "WSS_EXEC_ALT", ""),
    ) if u]
    if _ws_urls_nh:
        threading.Thread(
            target=_newheads_apply_loop,
            args=(pending, oracle_addr, asset_token, _lst_tokens, _ws_urls_nh,
                  agg_cs, agg_to_asset),
            daemon=True,
            name="svr_newheads",
        ).start()
        print(f"[SVR_SCHED] newHeads thread started ({len(_ws_urls_nh)} WSS candidates, free-first)")
    else:
        print("[SVR_SCHED] newHeads thread skipped (no WS URL in config)")

    def _block_ts(bn: int) -> int:
        if bn not in block_ts_cache:
            block_ts_cache[bn] = w3.eth.get_block(bn)["timestamp"]
            if len(block_ts_cache) > 256:
                for k in list(block_ts_cache)[:128]:
                    block_ts_cache.pop(k, None)
        return block_ts_cache[bn]

    def _fire_if_applied(asset: str, reason: str) -> bool:
        """Поллим getAssetPrice; если применилась новая цена — сидим store + notify."""
        _pend = pending.get(asset) or {}
        _ok, p = _is_applied(w3, oracle_addr, asset, asset_token[asset], _pend)
        if not _ok:
            return False  # ещё старая цена — apply не произошёл
        if _by_feed() and not _pend.get("_applied"):
            _pend["_applied"] = True
            _note_applied_lag(_pend)
        _set_applied(asset, p)
        _clear_ahead(asset, int(_pend.get("round") or 0))   # BR12: после записи applied
        clear_applied_uncertain(asset)        # FIX-A: apply подтверждён → окно закрыто
        clear_apply_window(asset)             # FIX-SVR-APPLY-WINDOW: гонка окончена
        notify_update(asset)
        pending.pop(asset, None)
        if reason == "unlock":
            _stats["unlock_fired"] += 1
        else:
            _stats["applied_fired"] += 1
        print(f"[SVR_SCHED] APPLIED {asset} price=${p:.4f} via={reason} → store+wake"
              + (f" round={_pend.get('round', 0)} N*={_pend.get('n_star')}" if _by_feed() else ""))
        if _by_feed():
            # BR7: цена уже на `latest` — будим Morpho сейчас (дедуп с newHeads-путём).
            _wake_morpho(asset, _pend.get("round", 0),
                         "unlock" if reason == "unlock" else "applied", _pend.get("t_star"))
        # FIX-SVR-LST-COMPOSITE (2026-06-12): getAssetPrice(LST) флипается в ТОМ ЖЕ
        # apply-блоке, что и WETH (наследует SVR-задержку) → on-chain подтверждено.
        # Сеем applied-цены LST-композитов сразу, чтобы LST/стейбл пары (weETH/USDC)
        # получили тот же предиктивный wake в apply-блок, а не ждали 1s async-поллинга.
        if asset == "WETH":
            for _lst_sym, _lst_tok in _lst_tokens.items():
                _lp = _get_applied_price(w3, oracle_addr, _lst_tok)
                if _lp and _lp > 0:
                    set_applied_oracle_price(_lst_sym, _lp)
                    clear_applied_uncertain(_lst_sym)   # FIX-A: LST флипается в apply-блоке WETH
                    notify_update(_lst_sym)
        return True

    # FIX-A: warm-набор = Dual-активы + LST-композиты (их applied тоже читаем напрямую).
    _warm_tokens = dict(asset_token)
    _warm_tokens.update(_lst_tokens)

    _last_logs_scan = 0.0
    _last_warm_refresh = 0.0
    _last_stats_emit = 0.0
    from services import local_head as _local_head   # LH (02.11)
    while not KILL_EVENT.is_set():
        now = time.time()
        set_applied_scheduler_heartbeat()   # FIX-A: store жив, пока крутится этот цикл

        # R6: возврат к голове списка через _HEAD_RETRY_SEC.
        if _url_idx != 0 and now - _rotated_at >= _HEAD_RETRY_SEC:
            _rotate("возврат к голове", to=0)

        # ── (a) getLogs-скан агрегаторов: новые раунды / unlock / cutoff ──────
        # LH (02.11): поток newHeads говорит «нового блока нет» → скан без RPC пропускаем. Новый блок —
        # прежний путь: голова у ТОГО ЖЕ узла, что отдаёт getLogs (окна без перекрытия — согласованность
        # важнее; разлок/AnswerUpdated не потерять). Матрица 13:00–13:10: svr_apply 1405 выз/10 мин.
        _lh = _local_head.sealed_head("svr_apply") if last_scan_block else 0
        _skip_scan = bool(_lh) and _lh <= last_scan_block
        if now - _last_logs_scan >= _POLL_LOGS_SEC and not _skip_scan:
            _last_logs_scan = now
            try:
                head = w3.eth.block_number
                _note_confirm_head(head)        # BR3 (F4): голова для свежести ответов confirm Morpho
                frm = last_scan_block + 1 if last_scan_block else head - 8
                if frm <= head:
                    logs = w3.eth.get_logs({
                        "fromBlock": hex(max(0, frm)), "toBlock": hex(head),
                        "address": agg_cs,
                        "topics": [[_ANSWER_UPDATED, _SECONDARY_ROUND, _CUTOFF_SET]],
                    })
                    last_scan_block = head
                    # сортируем: AnswerUpdated (schedule) до SecondaryRoundIdUpdated (unlock)
                    for log in sorted(logs, key=lambda l: 0 if (
                            "0x" + l["topics"][0].hex().removeprefix("0x")) == _ANSWER_UPDATED else 1):
                        _handle_log(log, agg_to_asset, asset_cutoff, last_round,
                                    pending, _block_ts, oracle_addr, asset_token, w3)
            except Exception as e:
                es = str(e)
                # R6: + 4xx/5xx узла (blastapi 400 на окне >10 блоков, 401/402/403 квоты).
                if ("429" in es or "Too Many" in es or "timeout" in es.lower()
                        or any(c in es for c in ("400", "401", "402", "403", "413", "500", "502", "503"))):
                    _rotate(f"logs err {es[:40]}")
                last_scan_block = 0  # пере-инициализируем окно после ошибки

        # ── (b) тесное окно apply: поллим getAssetPrice для созревших pending ──
        for asset in list(pending):
            p = pending[asset]
            # FIX-B: pre-warm liq_price/presign до apply_ts — чтобы scan_loop в
            # apply-блок стрелял по свежему presign, не теряя первенства.
            if not p.get("_prewarmed") and now >= p["apply_ts"] - _PREWARM_LEAD:
                p["_prewarmed"] = True
                notify_attack_refresh(asset)
                _stats["prewarms"] += 1
            # Разлока не случилось — цена применяется сама по cutoff. Момент
            # детерминирован (apply_ts), и с него позиция ликвидируема для всех.
            if not p.get("_mwoken") and now >= p["apply_ts"]:
                p["_mwoken"] = True
                _wake_morpho(asset, p.get("round", 0),
                             "unlock" if p.get("is_unlock") else "cutoff", p.get("t_star"))
                if asset == "WETH":
                    for _lst_sym in _lst_tokens:
                        notify_attack_refresh(_lst_sym)
            if now >= p.get("detect_ts", p["apply_ts"] - _TIGHT_WINDOW_LEAD):
                _applied = _fire_if_applied(asset, "unlock" if p.get("is_unlock") else "apply")
                # FIX-A: apply_ts прошёл, но новая цена ещё не подтверждена →
                # applied честно неизвестна (RPC-лаг/сбой) → Gate 12s блокирует.
                if not _applied and now >= p["apply_ts"] and not p.get("_uncertain"):
                    p["_uncertain"] = True
                    _stats["uncertain_windows"] += 1
                    mark_applied_uncertain(asset)
                    if asset == "WETH":
                        for _lst_sym in _lst_tokens:
                            mark_applied_uncertain(_lst_sym)
            # Таймаут — ПОСЛЕ apply_ts (а не регистрации): apply наступает через
            # ~cutoff=30s, поэтому ждать надо apply_ts + grace, иначе pending
            # вытесняется до открытия окна и APPLIED никогда не срабатывает.
            if asset in pending and now > p["apply_ts"] + _PENDING_GRACE:
                pending.pop(asset, None)
                _stats["timeouts"] += 1
                # FIX-A: снимаем uncertain и финально подсеиваем store текущей
                # on-chain ценой — чтобы не залипнуть на пропущенном apply.
                clear_applied_uncertain(asset)
                clear_apply_window(asset)   # FIX-SVR-APPLY-WINDOW
                _fin = _read_applied(w3, oracle_addr, asset, asset_token[asset])
                if _fin:
                    _set_applied(asset, _fin)
                _clear_ahead(asset, int(p.get("round") or 0))   # BR12: срок pending вышел
                if asset == "WETH":
                    for _lst_sym in _lst_tokens:
                        clear_applied_uncertain(_lst_sym)

        # ── (c) FIX-A warm-refresh: держим applied-store тёплым между апплаями ──
        # BR7: под фидом warm не нужен — applied-store читает только Aave-гейт (на Base выкл.).
        if not _by_feed() and now - _last_warm_refresh >= _WARM_REFRESH_SEC:
            _last_warm_refresh = now
            for _wa, _wtok in _warm_tokens.items():
                if _wa in pending:
                    continue   # pending активы ведёт тесный apply-полл выше
                _wp = _get_applied_price(w3, oracle_addr, _wtok)
                if _wp:
                    set_applied_oracle_price(_wa, _wp)
                    _stats["warm_refreshed"] += 1

        # ── (d) FIX-B: периодический лог hit-rate scheduler'а ─────────────────
        if now - _last_stats_emit >= _STATS_EMIT_SEC:
            _last_stats_emit = now
            print(f"[SVR_SCHED] stats={_stats_line()}")
            if _svr_shot.enabled():
                print(f"[SVR_SHOT] stats={_svr_shot.get_stats()}")   # B4a

        # Спим тесно если есть созревающий pending, иначе расслабленно
        _soonest = min((p.get("detect_ts", p["apply_ts"] - _TIGHT_WINDOW_LEAD)
                        for p in pending.values()), default=None)
        if _soonest is not None and now >= _soonest:
            time.sleep(_TIGHT_POLL_SEC)
        else:
            time.sleep(_POLL_LOGS_SEC)

    print(f"[SVR_SCHED] stopped — stats={_stats_line()}")


def _handle_log(log, agg_to_asset, asset_cutoff, last_round, pending,
                block_ts_fn, oracle_addr, asset_token, w3):
    topic0 = "0x" + log["topics"][0].hex().removeprefix("0x")
    asset = agg_to_asset.get((log.get("address") or "").lower())
    if not asset:
        return

    if topic0 == _ANSWER_UPDATED:
        rnd = int.from_bytes(log["topics"][2], "big")
        if rnd <= last_round.get(asset, 0):
            return
        last_round[asset] = rnd
        # FIX-SVR-APPLY-WINDOW: AnswerUpdated(int256 indexed current, uint256 indexed
        # roundId, uint256 updatedAt) — topics[1] = цена раунда, который применится
        # через cutoff. Нужна Gate 12s, чтобы посчитать HF ПОСЛЕ применения.
        try:
            _round_price = (int.from_bytes(log["topics"][1], "big", signed=True)
                            / config.chainlink_scale(asset))   # BR6: ZEC/USD 1e18
        except Exception:
            _round_price = 0.0
        try:
            _ev_blk = (int(log["blockNumber"], 16)
                       if isinstance(log["blockNumber"], str) else int(log["blockNumber"]))
        except Exception:
            _ev_blk = 0
        try:
            ev_ts = block_ts_fn(_ev_blk)
        except Exception:
            ev_ts = time.time()
        cutoff = asset_cutoff.get(asset, _DEFAULT_CUTOFF_SEC)
        # BR7: N* и ts(N*) — те же формулы, что у выстрела по времени (B4a).
        n_star = t_star = None
        if _ev_blk > 0:
            n_star = _svr_shot.apply_block(_ev_blk, cutoff)
            t_star = _bt.t(n_star)
        apply_ts = ev_ts + cutoff
        detect_ts = apply_ts - _TIGHT_WINDOW_LEAD
        if _by_feed() and t_star:
            # окно H2-1, будильник и ARMED — с момента, когда `latest` отдаёт блок N*
            apply_ts = t_star + _latest_lag(n_star)
            detect_ts = t_star - float(getattr(config, "SVR_APPLY_DETECT_LEAD_SEC", 0.3))
        # BR12 (F13): кэш цены впереди оракула рынка до apply этого раунда
        for _sib in _siblings_of(asset):
            mark_svr_ahead(_sib, rnd)
        # baseline = текущая применённая цена (ДО apply); apply детектим по её смене
        baseline = _read_applied(w3, oracle_addr, asset, asset_token[asset])
        # FIX-A: baseline = актуальная applied-цена (раунд ещё НЕ применён) — держим
        # store тёплым на каждом новом раунде, чтобы Gate 12s видел верный applied.
        if baseline:
            _set_applied(asset, baseline)
        pending[asset] = {
            "round": rnd, "apply_ts": apply_ts, "detect_ts": detect_ts,
            "n_star": n_star, "t_star": t_star,
            "baseline": baseline, "registered": time.time(),
            "round_price": _round_price,
        }
        set_apply_window(asset, apply_ts, _round_price, rnd)
        try:
            _svr_shot.on_round(asset, rnd, _round_price, _ev_blk, cutoff, "sealed")   # B4a
        except Exception as _se:
            print(f"[SVR_SHOT] on_round error {asset}: {_se}")
        _stats["scheduled"] += 1
        print(f"[SVR_SCHED] scheduled {asset} round={rnd} apply_in={apply_ts - time.time():.0f}s "
              f"(cutoff={cutoff:.0f}s baseline=${baseline or 0:.2f} N*={n_star})")

    elif topic0 == _SECONDARY_ROUND:
        # Досрочный unlock через SVR/Atlas — apply произошёл сейчас.
        if asset not in pending:
            # раунд могли не успеть зарегистрировать — всё равно проверим apply
            pending[asset] = {"round": last_round.get(asset, 0),
                              "apply_ts": time.time(), "baseline": None,
                              "registered": time.time(), "is_unlock": True}
        else:
            pending[asset]["apply_ts"] = time.time()
            pending[asset]["is_unlock"] = True
        pending[asset]["detect_ts"] = pending[asset]["apply_ts"] - _TIGHT_WINDOW_LEAD
        # FIX-SVR-APPLY-WINDOW: досрочный unlock — apply уже сейчас, сдвигаем окно.
        set_apply_window(asset, pending[asset]["apply_ts"],
                         pending[asset].get("round_price", 0.0),
                         pending[asset].get("round", 0))
        # H2-3 (разбор 2026-09-15): снимаем ставку транзакции, ОПЛАТИВШЕЙ разлок.
        # Цена рождается внутри неё, поэтому наша посылка держится на её месте в блоке,
        # а секвенсер сортирует внутри батча по убыванию priority fee. 15.09 наши
        # 0.05 gwei против 0.009666 gwei Atlas'а поставили нас на idx 180 против его
        # idx 182 — впереди разлока, то есть в `position is healthy` гарантированно.
        # Чтение холодное: один eth_getTransactionByHash на разлок (~9% раундов), в
        # потоке scheduler'а, вне горячего пути. Не прочиталось — гейт возьмёт пол.
        _unlock_tip = 0
        try:
            _txh = log.get("transactionHash")
            if _txh is not None:
                _tx = w3.eth.get_transaction(_txh)
                _unlock_tip = int(_tx.get("maxPriorityFeePerGas") or 0)
                if not _unlock_tip:
                    _gp = int(_tx.get("gasPrice") or 0)
                    _bf = int((w3.eth.get_block(_tx["blockNumber"]) or {}).get("baseFeePerGas") or 0)
                    _unlock_tip = max(0, _gp - _bf)
        except Exception:
            _unlock_tip = 0
        mark_svr_unlock(asset, pending[asset]["apply_ts"], _unlock_tip)
        for _sib in _siblings_of(asset):
            if _sib != asset:
                mark_svr_unlock(_sib, pending[asset]["apply_ts"], _unlock_tip)
        print(f"[SVR_SCHED] UNLOCK {asset} (SecondaryRoundIdUpdated) → immediate apply check"
              f"{f' | tip разлока {_unlock_tip / 1e9:.6f} gwei' if _unlock_tip else ' | tip разлока не прочитан'}")
        _wake_morpho(asset, pending[asset].get("round", 0), "unlock")
        _svr_shot.on_unlock(asset, pending[asset].get("round", 0))   # B4a

    elif topic0 == _CUTOFF_SET:
        data = log["data"]
        raw = data if isinstance(data, bytes) else bytes.fromhex(data[2:])
        new_cutoff = float(int.from_bytes(raw, "big"))
        old = asset_cutoff.get(asset)
        asset_cutoff[asset] = new_cutoff
        _svr_shot.set_cutoff(asset, new_cutoff)                      # B4a
        _stats["cutoff_changes"] += 1
        print(f"[SVR_SCHED] CutoffTimeSet {asset}: {old}s → {new_cutoff}s")


def on_preconf_unlock(asset: str, block: int, tx_hash: str = "") -> None:
    """BR19b: `SecondaryRoundIdUpdated` по агрегатору `asset` увиден во ФЛЕШБЛОКЕ
    (services/flashblocks_feed) — раньше запечатанного блока, по которому его ловят
    getLogs-скан и newHeads-WS этого модуля.

    Разбор 13.10 00:51: лента видела транзакцию Atlas (разлок cbXRP + 15 ликвидаций) в
    27.415, бэкранер забрал остаток в 27.780, scheduler — `UNLOCK cbXRP` только в 29.793.
    Делаем ровно то, что делает ветка разлока в `_handle_log`, кроме чтения ставки (она здесь
    не нужна — см. price_cache.mark_svr_unlock_landed): окно применения закрывается сейчас,
    множитель «цена раунда / применённая» запоминается для confirm@latest, Morpho будится.
    Ветка запечатанного блока остаётся как была: она же — страховка, если флешблок не лёг."""
    if not getattr(config, "FLASHBLOCKS_SVR_UNLOCK", True):
        return
    now = time.time()
    rnd = 0
    sibs = _siblings_of(asset)
    own: dict = {}
    for sib in sibs:
        w = get_apply_window(sib)
        mult = 0.0
        if w and now < w[0]:
            # окно ещё открыто → разлок именно этого раунда, цена раунда известна
            rnd = rnd or int(w[2] or 0)
            applied = get_applied_oracle_price(sib, max_age_s=120.0)
            if w[1] > 0 and applied and applied > 0:
                mult = float(w[1]) / float(applied)
            set_apply_window(sib, now, w[1], w[2])
        own[sib] = mult
    # SIB2 (30.10 18:53, cbBTC round 12705): окно заводится на одного соседа агрегатора (tBTC), у
    # cbBTC множитель был «?» → confirm@latest не двигал HF (1.0006 вместо 0.9975), хвост после Atlas
    # ушёл в ARMED, а 0x20f6 забрал его флешблоком позже. Под фидом цена раунда и «применено» —
    # одни на агрегатор, множитель тоже: сосед без своего окна берёт известный.
    feed_mult = next((m for m in own.values() if m), 0.0) if _by_feed() else 0.0
    mults = []
    for sib in sibs:
        mult = own[sib] or feed_mult
        mark_svr_unlock_landed(sib, block, mult, now)
        mults.append(f"{sib}×{mult:.6f}" + ("(sib)" if mult and not own[sib] else "")
                     if mult else f"{sib}×?")
    _clear_ahead(asset, rnd)
    _stats["preconf_unlock"] += 1
    try:                                   # BR20a: подписанные выстрелы раунда — в путь сейчас
        _svr_shot.on_unlock(asset, rnd, "preconf")
    except Exception as _se:
        print(f"[SVR_SHOT] on_unlock(preconf) error {asset}: {type(_se).__name__}: {_se}")
    print(f"[SVR_SCHED] UNLOCK(preconf) {asset} blk={block} round={rnd} "
          f"tx={(tx_hash or '')[:12]} mult={','.join(mults)} → wake")
    _wake_morpho(asset, rnd, "unlock-preconf")


def get_stats() -> dict:
    return dict(_stats)
