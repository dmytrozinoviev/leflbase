"""
Oracle TX Worker — Stage 19 (Orderflow Strategy Layer).

Monitors Chainlink price feed AnswerUpdated events via eth_getLogs.
When a new oracle round is detected, immediately:
  1. Computes predicted HF for ALL watchlist positions (inline, no queue hop)
  2. Queues high-risk positions for immediate on-chain HF verification
  3. Emits ORACLE_PRE_UPDATE to event_bus for downstream consumers
  4. Logs to orderflow_signals DB

Relationship to price_worker:
  price_worker (WebSocket) → ~50ms → updates price_cache → PRICE_UPDATE
                                      → hf_worker → decision_worker

  oracle_tx_worker (polling) → ~250ms → ORACLE_PRE_UPDATE + positions_queue
                                (runs parallel, different purpose)

The positions_queue injection starts position_breakdown_worker fetching
on-chain data BEFORE hf_worker finishes processing the PRICE_UPDATE event.
This gives a head start for fast-declining positions.

Key design: oracle_tx_worker does NOT replace price_worker. They run in
parallel. price_worker maintains low-latency price_cache; oracle_tx_worker
provides analytics, pre-signal scoring, and redundant positions_queue push.
"""

import time
import threading

from web3 import Web3

from core.event_bus import publish
from core.event_types import ORACLE_PRE_UPDATE
from core.kill_switch import KILL_EVENT
from services.url_mask import host_of as _host_of, mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config  # LH (02.11): config.ORACLE_LOGS_RESCAN_WINDOW_SEC
from config import chainlink_scale
from config import (
    ORACLE_TX_ENABLED,
    ORACLE_TX_SCAN_SEC,
    CHAINLINK_FEEDS,
)
from cache.watchlist_cache import get_positions, get_positions_by_debt
from cache.price_cache import (
    get_price, get_oracle_price, set_onchain_round_seen,
    update_oracle_price, update_price, notify_update,
    confirm_weth_derived_round_seen, get_last_http_confirmed_oracle_price,
)
from analysis.liquidation_pre_signal_detector import (
    detect_from_oracle_update,
    detect_from_oracle_debt_update,
)
from queues.positions_queue import add_addresses, PRIORITY_HOT
import db.database as _db
from cache import rpc_usage_tracker as _rpc_track
import services.worker_health_monitor as _health


# ── Chainlink AnswerUpdated event ─────────────────────────────────────────────

# AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)
# Indexed: current (topic[1]), roundId (topic[2])
# Non-indexed data: updatedAt (uint256)
# NOTE: Chainlink AccessControlledOffchainAggregator uses uint256 (not uint80) for roundId.
# Bug history: was "uint80" → topic 0x5b196ccf... (wrong, never matched any log).
# Correct topic: 0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f
_ANSWER_UPDATED_TOPIC = "0x" + Web3.keccak(
    text="AnswerUpdated(int256,uint256,uint256)"
).hex()


# ── Round deduplication ───────────────────────────────────────────────────────

# {feed_address_lower: last_seen_round_id}
_last_round: dict[str, int] = {}


# ── Worker stats ──────────────────────────────────────────────────────────────

_lock  = threading.Lock()
_stats = {
    "scans":            0,
    "updates_detected": 0,
    "signals_emitted":  0,
    "borrowers_queued": 0,
    "liquidatable_pre": 0,
    # P2 #25 (2026-05-30): per-reason failure counters. Previously decode/RPC errors were
    # swallowed (return on ≤0 decode, `except: pass` on round_seen/oracle update) with NO
    # counter — so a Chainlink report/digest format change would silently kill detection
    # while updates_detected kept rising. These make the silent death observable.
    "decode_fail":       0,   # AnswerUpdated topic decoded to a non-positive price/ratio
    "round_seen_err":    0,   # set_onchain_round_seen() raised
    "oracle_update_err": 0,   # update_oracle_price()/update_price() path raised
    "process_log_err":   0,   # outer per-log handler raised
}
_last_update: dict = {}


def _bump_stat(field: str) -> None:
    """P2 #25: increment a failure counter (thread-safe)."""
    with _lock:
        _stats[field] = _stats.get(field, 0) + 1


def get_stats() -> dict:
    with _lock:
        return {**_stats, "last_update": dict(_last_update)}


# P2 #25: "silent decode death" watchdog. If a Chainlink report/digest format change makes
# every AnswerUpdated decode to ≤0, decode_fail climbs while signals_emitted stalls — detection
# is dead but the worker looks healthy. Periodically diff the two and CRITICAL-alert once per
# cooldown when decode_fail surges with zero new signals.
_decode_watch = {
    "last_check_ts":    0.0,
    "last_decode_fail": 0,
    "last_signals":     0,
    "last_alert_ts":    0.0,
}
_DECODE_WATCH_INTERVAL_SEC = 60.0
_DECODE_WATCH_FAIL_THRESHOLD = 5     # ≥5 decode failures in a window with 0 new signals
_DECODE_WATCH_ALERT_COOLDOWN = 600.0


def _check_decode_health() -> None:
    """P2 #25: run from the scan loop; alerts if decode is silently failing."""
    now = time.time()
    if now - _decode_watch["last_check_ts"] < _DECODE_WATCH_INTERVAL_SEC:
        return
    with _lock:
        decode_fail = _stats.get("decode_fail", 0)
        signals     = _stats.get("signals_emitted", 0)
    d_fail    = decode_fail - _decode_watch["last_decode_fail"]
    d_signals = signals - _decode_watch["last_signals"]
    _decode_watch["last_check_ts"]    = now
    _decode_watch["last_decode_fail"] = decode_fail
    _decode_watch["last_signals"]     = signals
    if (d_fail >= _DECODE_WATCH_FAIL_THRESHOLD and d_signals == 0
            and now - _decode_watch["last_alert_ts"] > _DECODE_WATCH_ALERT_COOLDOWN):
        _decode_watch["last_alert_ts"] = now
        msg = (
            "🔴 <b>ORACLE_TX decode failing</b>\n"
            f"{d_fail} AnswerUpdated decode failures in the last "
            f"{_DECODE_WATCH_INTERVAL_SEC:.0f}s with 0 new signals.\n"
            "Possible Chainlink report/digest format change — detection may be dead."
        )
        print(f"[ORACLE_TX] WATCHDOG: {d_fail} decode_fail / 0 signals — possible format change")
        try:
            from tg.notifier import send_direct
            send_direct(msg)
        except Exception:
            pass


# ── Price / round decoding ────────────────────────────────────────────────────

def _decode_price_from_topic(topic, scale: float = 1e8) -> float:
    """
    Decode Chainlink oracle price from AnswerUpdated's indexed `current` (int256).
    topic[1] = current price, 8 decimals for USD feeds.
    """
    if isinstance(topic, bytes):
        raw = int.from_bytes(topic, byteorder="big", signed=False)
    elif isinstance(topic, int):
        raw = topic
    else:
        raw = int(str(topic), 16)

    # Interpret as signed int256 (two's complement)
    if raw >= (1 << 255):
        raw -= (1 << 256)

    return raw / scale   # Chainlink: 1e8, у ZEC/USD 1e18 (BR6, config.chainlink_scale)


def _decode_round_id_from_topic(topic) -> int:
    """Decode uint256 roundId from indexed topic."""
    if isinstance(topic, bytes):
        return int.from_bytes(topic, byteorder="big", signed=False)
    elif isinstance(topic, int):
        return topic
    return int(str(topic), 16)


# ── Main worker ───────────────────────────────────────────────────────────────

# ── FIX-1.5 (2026-06-10, аудит пролива 06-05): ws_lead regression watchdog ───
# 05:21–09:33 06-05 ws_lead для LST-активов был залочен >1000ms ~4 часа
# (BUG-WS_LEAD_LST) → gate 16 HARD BLOCK → 57,688 скипов, пропущена вся утренняя
# волна (~$115k категория). Root cause починен, но класс бага «тихий гейт-блок
# на часы» обязан детектиться за минуты: ws_lead>1000ms у актива дольше 2 мин →
# принудительный re-confirm через latestRoundData (та же механика что bootstrap)
# + TG-алерт (throttle 30 мин/актив).
_WSL_CHECK_INTERVAL_SEC = 30.0
_WSL_STUCK_MS           = 1000.0
_WSL_STUCK_SEC          = 120.0
_WSL_ALERT_THROTTLE_SEC = 1800.0
_wsl_last_check: float = 0.0
_wsl_stuck_since: dict[str, float] = {}
_wsl_last_alert: dict[str, float] = {}
_WSL_ROUND_ABI = [{
    "inputs": [], "name": "latestRoundData",
    "outputs": [
        {"name": "roundId",         "type": "uint80"},
        {"name": "answer",          "type": "int256"},
        {"name": "startedAt",       "type": "uint256"},
        {"name": "updatedAt",       "type": "uint256"},
        {"name": "answeredInRound", "type": "uint80"},
    ],
    "stateMutability": "view", "type": "function",
}]


# ── P2 (разбор пролива 2026-08-28): re-confirm НЕ через возможно-мёртвый logs-пул ──
# `w3` сюда приходил из `rpc_logs_pool`, где вторым по рангу стоял base.lava.build. Когда
# Lava начала отдавать 410 Gone, watchdog не мог сделать НИ ОДНОГО re-confirm'а:
#   17:59:14 WS_LEAD_WATCHDOG re-confirm failed tBTC: 410 Client Error: Gone …
#   17:59:14 WS_LEAD_WATCHDOG tBTC stuck lead=961252ms for 721s → re-confirm FAILED
# Каждые 30с, TG-алерт раз в 30 мин на актив. Теперь у re-confirm'а СВОЙ короткий список
# заведомо живых эндпоинтов с ротацией при отказе; переданный `w3` остаётся первым
# кандидатом (он же дешевле — соединение уже прогрето).
_WSL_RPC_CANDIDATES: list[str] = []
_wsl_rpc_idx = 0
_wsl_w3 = None


def _wsl_candidates() -> list[str]:
    global _WSL_RPC_CANDIDATES
    if _WSL_RPC_CANDIDATES:
        return _WSL_RPC_CANDIDATES
    import config as _cfg
    out: list[str] = []
    # R8 (2026-09-27): base.org — в хвост (общий лимит с mainnet-preconf).
    for u in (getattr(_cfg, "RPC_PUBLICNODE", ""), getattr(_cfg, "RPC_TENDERLY", ""),
              getattr(_cfg, "RPC_BLASTAPI", ""), getattr(_cfg, "RPC_DRPC", ""),
              getattr(_cfg, "RPC_WARM", ""), getattr(_cfg, "RPC_NATIVE", "")):
        if isinstance(u, str) and u and u not in out:
            out.append(u)
    _WSL_RPC_CANDIDATES = out
    return out


def _wsl_w3_next(rotate: bool = False):
    """Web3 для re-confirm'а: своя ротация, независимая от logs-пула."""
    global _wsl_w3, _wsl_rpc_idx
    cands = _wsl_candidates()
    if not cands:
        return None
    if rotate or _wsl_w3 is None:
        if rotate:
            _wsl_rpc_idx = (_wsl_rpc_idx + 1) % len(cands)
        from services.web3_factory import make_w3   # BR2b (F9): без повторов под WEB3_NO_RETRY
        _wsl_w3 = make_w3(cands[_wsl_rpc_idx % len(cands)], timeout=(3.0, 6.0))
    return _wsl_w3


def _wsl_endpoint_name() -> str:
    cands = _wsl_candidates()
    if not cands:
        return "n/a"
    return cands[_wsl_rpc_idx % len(cands)].split("//")[-1].split("/")[0][:40]


def _ws_lead_watchdog(w3, feed_map: dict[str, str]) -> None:
    """FIX-1.5: детект и авто-восстановление залипшего ws_lead (см. блок выше)."""
    global _wsl_last_check
    now = time.time()
    if now - _wsl_last_check < _WSL_CHECK_INTERVAL_SEC:
        return
    _wsl_last_check = now
    try:
        from cache.price_cache import get_ws_lead_ms
        from config import LST_FEED_TO_ASSET as _lfta
    except Exception:
        return
    # symbol → aggregator addr; composite LST (weETH) мапится на свой ratio-фид
    _sym_to_agg: dict[str, str] = {
        _lfta.get(_fsym, _fsym): _agg for _agg, _fsym in feed_map.items()
    }
    for _sym, _agg in _sym_to_agg.items():
        try:
            _lead = get_ws_lead_ms(_sym)
        except Exception:
            continue
        if _lead is None or _lead < _WSL_STUCK_MS:
            _wsl_stuck_since.pop(_sym, None)
            continue
        _first = _wsl_stuck_since.setdefault(_sym, now)
        if now - _first < _WSL_STUCK_SEC:
            continue
        # Залип >2 мин: re-confirm on-chain round (latestRoundData = authoritative
        # HTTP-источник, идентично startup bootstrap) → ws_lead сбрасывается.
        _recovered = False
        _wsl_err = ""
        _d = None
        # Пробуем переданный w3 (logs-пул), затем СВОЙ список живых эндпоинтов с ротацией.
        for _attempt in range(1 + len(_wsl_candidates())):
            _src = w3 if _attempt == 0 else _wsl_w3_next(rotate=_attempt > 1)
            if _src is None:
                break
            try:
                _c = _src.eth.contract(
                    address=Web3.to_checksum_address(_agg), abi=_WSL_ROUND_ABI,
                )
                _d = _c.functions.latestRoundData().call()
                break
            except Exception as _e:
                _wsl_err = f"{type(_e).__name__}: {str(_e)[:80]}"
                _d = None
        try:
            if _d is None:
                raise RuntimeError(_wsl_err or "no endpoint answered")
            if _sym in _lfta.values():   # composite LST: answer = ratio 1e18
                _ratio = _d[1] / 1e18
                # FIX-WSL-CONFIRMED-WETH (P2): предпочесть HTTP-подтверждённый WETH —
                # get_oracle_price может вернуть pending calldata-значение (Gate 12b).
                _weth_p = (get_last_http_confirmed_oracle_price("WETH")
                           or get_oracle_price("WETH") or get_price("WETH") or 0.0)
                if _ratio > 0 and _weth_p > 0:
                    set_onchain_round_seen(_sym, confirmed_price=_ratio * _weth_p)
                    _recovered = True
            else:
                _p = _d[1] / chainlink_scale(_sym)
                if _p > 0:
                    set_onchain_round_seen(_sym, confirmed_price=_p)
                    _recovered = True
        except Exception as _wsl_exc:
            print(f"[ORACLE_TX] WS_LEAD_WATCHDOG re-confirm failed {_sym}: {_wsl_exc}")
        print(
            f"[ORACLE_TX] WS_LEAD_WATCHDOG {_sym} stuck lead={_lead:.0f}ms "
            f"for {now - _first:.0f}s → re-confirm {'OK' if _recovered else 'FAILED'}"
            + (f" ({_wsl_err} @ {_wsl_endpoint_name()})" if not _recovered and _wsl_err else "")
        )
        if _recovered:
            _wsl_stuck_since.pop(_sym, None)
        # P2 (2026-08-28): алерт слался ТОЛЬКО когда есть что чинить, и врал про причину.
        # «gate 16 блокировал fires» — это Aave-путь (workers/sniper_gates), а на Virginia
        # SUPPORTED_PROTOCOLS=["morpho"] и 24 Aave-воркера вообще не стартуют (main.py:622).
        # Три TG-алерта 28.08 были про мёртвый RPC, а текст отправлял читателя в Aave-гейт.
        # Теперь: последствие называется по факту протокола, и в тексте есть то, чем можно
        # действовать — актив, возраст залипания, КАКОЙ эндпоинт отказал и с какой ошибкой.
        # Успешный re-confirm (самовосстановление) больше не будит вообще.
        if (not _recovered
                and now - _wsl_last_alert.get(_sym, 0.0) > _WSL_ALERT_THROTTLE_SEC):
            _wsl_last_alert[_sym] = now
            try:
                import config as _cfg_wsl
                _protos = [p for p in getattr(_cfg_wsl, "SUPPORTED_PROTOCOLS", [])]
                _impact = ("gate 16 (ws_lead) блокирует Aave-fires" if "aave" in _protos
                           else f"ценовой контур деградировал; активные протоколы: "
                                f"{', '.join(_protos) or 'нет'} (gate 16 не исполняется)")
                from tg import notifier as _tg_wsl
                _tg_wsl.send_direct(
                    f"🩺 <b>ws_lead stuck: {_sym}</b>\n"
                    f"lead={_lead:.0f}ms дольше {(now - _first):.0f}s, "
                    f"re-confirm FAILED.\n"
                    f"Отказал эндпоинт: <code>{_wsl_endpoint_name()}</code>"
                    + (f" — {_wsl_err}" if _wsl_err else "") + "\n"
                    f"Последствие: {_impact}.\n"
                    f"(класс BUG-WS_LEAD_LST — пролив 06-05 стоил утра)"
                )
            except Exception:
                pass


# ── OM (02.11): слияние двух 4-Гц поллеров AnswerUpdated ─────────────────────────────────────────
# getLogs делает один oracle_logs_loop (sniper_oracle) — по объединению адресов (его 13 + наши 20) — и
# отдаёт КАЖДЫЙ успешный ответ (и пустой) сюда; ORACLE_TX ждёт на очереди и обрабатывает своим
# _process_oracle_log. Луп молчит дольше ORACLE_MERGE_STALE_SEC → ORACLE_TX опрашивает сам, как раньше.
# Матрица 13:00–13:10: oracle_tx 904 вызова blastapi/10 мин — дубль тех же логов. Откат: ORACLE_MERGE_POLLERS=0.
import queue as _queue

_merge_q: "_queue.Queue" = _queue.Queue(maxsize=20000)
_merge_addrs: list[str] = []          # checksum-адреса ORACLE_TX (агрегаторы + прокси-фолбэки)
_merge_state = {"t": 0.0, "to": 0, "delivered": 0, "dropped": 0}
_merge_lock = threading.Lock()


def _merge_enabled() -> bool:
    return bool(getattr(config, "ORACLE_MERGE_POLLERS", True))


def merged_addresses() -> list[str]:
    """Адреса, которые oracle_logs_loop добавляет в свой getLogs для ORACLE_TX (пусто — слияние выкл.)."""
    return list(_merge_addrs) if _merge_enabled() else []


def deliver(logs, to_block: int) -> None:
    """OM: oracle_logs_loop → ORACLE_TX. Вызывать на КАЖДОМ успешном getLogs (по нему судим, что луп жив)."""
    if not _merge_enabled() or not _merge_addrs:
        return
    with _merge_lock:
        _merge_state["t"] = time.monotonic()
        _merge_state["to"] = max(_merge_state["to"], int(to_block or 0))
    for lg in logs or ():
        try:
            _merge_q.put_nowait(lg)
            _merge_state["delivered"] += 1
        except _queue.Full:
            _merge_state["dropped"] += 1


def _merged_live() -> bool:
    if not _merge_enabled() or not _merge_addrs:
        return False
    with _merge_lock:
        t = _merge_state["t"]
    return t > 0 and time.monotonic() - t <= float(getattr(config, "ORACLE_MERGE_STALE_SEC", 5.0))


_merge_rep = {"t": 0.0, "prev": {}}


def _report_merge() -> None:
    """OM: раз в ORACLE_TX_REPORT_SEC — приращения счётчиков ORACLE_TX и слияния (приёмка: логи из очереди
    доходят до _process_oracle_log и дают updates_detected; без строки «работает» не доказать)."""
    now = time.monotonic()
    if not _merge_rep["t"]:
        _merge_rep["t"] = now
        return
    if now - _merge_rep["t"] < float(getattr(config, "ORACLE_TX_REPORT_SEC", 300.0)):
        return
    with _lock:
        cur = {k: _stats.get(k, 0) for k in ("scans", "updates_detected", "signals_emitted", "decode_fail",
                                             "process_log_err")}
    cur.update({k: _merge_state.get(k, 0) for k in ("delivered", "processed", "dropped")})
    prev, dt = _merge_rep["prev"], now - _merge_rep["t"]
    _merge_rep["t"], _merge_rep["prev"] = now, cur
    print(f"[ORACLE_TX] {dt:.0f}s: mode={'merged' if _merged_live() else 'own'} "
          + " ".join(f"{k}={cur[k] - prev.get(k, 0)}" for k in cur))


def oracle_tx_worker():
    """
    Background worker: polls Chainlink oracle events, identifies liquidatable positions.
    """
    if not ORACLE_TX_ENABLED:
        print("[ORACLE_TX] disabled (ORACLE_TX_ENABLED=False)")
        return

    from services.rpc_logs_pool import acquire_logs_slot_high as _acquire_slot
    # 🔴 R8 RPC-ревизии (2026-09-27, docs/2026-09-27_RPC_REVISION.md): это ВТОРОЙ 4-Гц
    # поллер AnswerUpdated (blockNumber каждые ORACLE_TX_SCAN_SEC + getLogs на новый блок).
    # Он брал w3 из общего rpc_logs_pool: голова Tenderly (soak 4 Гц — 429 на 18-й с),
    # дальше выбор по score — где base.org (36 мс, лимит общий с mainnet-preconf) выигрывает.
    # Теперь — тот же порядок и ТА ЖЕ таблица кулдаунов, что у oracle_logs_loop (R2):
    # blastapi → Chainstack → publicnode → …; 429 у одного — уходят оба, а не добивают узел
    # по очереди. Возврат к голове раз в _LOGS_HEAD_RETRY_SEC.
    import workers.sniper_oracle as _so
    _otx_pool = list(_so._ORACLE_LOGS_URL_POOL)
    _otx = {"idx": 0, "at": time.time()}

    def _otx_make(i: int) -> Web3:
        from services.web3_factory import make_w3   # BR2b (F9): без повторов под WEB3_NO_RETRY
        return make_w3(_otx_pool[i], timeout=3)

    def get_cold_w3(err=None) -> Web3:
        """На ошибке — кулдаун текущего URL по классу отказа и следующий вне кулдауна;
        без ошибки — возврат к первому остывшему, если пора."""
        now = time.time()
        if err is not None:
            _u = _otx_pool[_otx["idx"]]
            _cd = _so._logs_cooldown_for(str(err))
            _so._logs_url_cool_until[_u] = now + _cd
            _so._logs_url_err_count[_u] = _so._logs_url_err_count.get(_u, 0) + 1
            _otx["idx"] = _so._next_logs_idx(_otx_pool, _otx["idx"], now)
            _otx["at"] = now
            print(f"[ORACLE_TX] rotate → [{_otx['idx']}] {_host_of(_otx_pool[_otx['idx']])} "
                  f"({_mask_urls(err)[:60]}; {_host_of(_u)} cooldown {_cd:.0f}s)")
        elif _otx["idx"] != 0 and now - _otx["at"] >= _so._head_retry_sec(_otx_pool[_otx["idx"]]):
            _pref = _so._preferred_logs_idx(_otx_pool, now)
            _otx["at"] = now
            if _pref < _otx["idx"]:
                _otx["idx"] = _pref
                print(f"[ORACLE_TX] rotate → [{_pref}] {_host_of(_otx_pool[_pref])} (возврат к голове)")
        return _otx_make(_otx["idx"])

    def on_cold_429(_e) -> bool:
        return True   # любая ошибка узла — ротация (класс кулдауна решает get_cold_w3(err))

    def _get_logs(_w3, flt):
        return _w3.eth.get_logs({**flt, "fromBlock": hex(flt["fromBlock"]),
                                 "toBlock": hex(flt["toBlock"])}), flt["toBlock"]

    w3 = get_cold_w3()

    # Build feed address → asset symbol map.
    # 2026-05-26: USD-фиды + LST ratio-фиды (_ETH суффикс).
    # Раньше ratio-фиды исключались, но HTTP-only set_onchain_round_seen архитектура
    # требует чтобы oracle_tx_worker подтверждал on-chain round и для composite LST,
    # иначе gate 16 ws_lead навсегда BLOCKED для corr-LST main-loop fires.
    _USD_FEED_NAME = "_usd"
    # composite LST asset name → ratio feed name (для дедупликации в _process_oracle_log)
    # P2 #22: single source of truth in config (was a local copy).
    from config import LST_FEED_TO_ASSET as _LST_FEED_TO_ASSET
    _proxy_map: dict[str, str] = {
        addr.lower(): sym
        for sym, addr in CHAINLINK_FEEDS.items()
    }

    # Chainlink EACAggregatorProxy wraps an underlying AccessControlledOffchainAggregator.
    # AnswerUpdated is emitted by the AGGREGATOR, not the proxy.
    # Resolve proxy → aggregator at startup so get_logs targets the right address.
    _AGGREGATOR_ABI = [{
        "inputs": [], "name": "aggregator",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view", "type": "function",
    }]
    feed_map: dict[str, str] = {}  # aggregator_addr_lower → symbol (feed-level, e.g. "weETH_ETH" or "WETH")
    for proxy_addr_lower, sym in _proxy_map.items():
        try:
            proxy = w3.eth.contract(
                address=Web3.to_checksum_address(proxy_addr_lower),
                abi=_AGGREGATOR_ABI,
            )
            agg_addr = proxy.functions.aggregator().call()
            feed_map[agg_addr.lower()] = sym
        except Exception as e:
            # Fallback: use proxy address (may miss events, but don't crash)
            feed_map[proxy_addr_lower] = sym
            print(f"[ORACLE_TX] aggregator() failed for {sym} proxy {proxy_addr_lower[:10]}: {e}")

    feed_addresses = [Web3.to_checksum_address(a) for a in feed_map.keys()]
    _merge_addrs[:] = feed_addresses     # OM: oracle_logs_loop читает их для общего getLogs

    # Share the resolution with the other AnswerUpdated consumers (oracle_logs_loop,
    # flashblocks_feed) so they don't repeat these RPC calls — or, worse, repeat the
    # proxy-address mistake this block exists to avoid (Phase 6 подсессия 2/2).
    try:
        from services.chainlink_aggregators import register_aggregators as _reg_aggs
        _reg_aggs({a: s for a, s in feed_map.items()
                   if a not in _proxy_map})   # skip entries that fell back to the proxy
    except Exception as _ra_err:
        print(f"[ORACLE_TX] register_aggregators failed: {_ra_err}")

    print(
        f"[ORACLE_TX] monitoring {len(feed_addresses)} Chainlink aggregators — "
        f"poll every {ORACLE_TX_SCAN_SEC}s"
    )

    # Bootstrap _last_http_confirmed_price for all feeds at startup.
    # oracle_tx_worker starts from current_block-10 (~2.5s). Rarely-updating oracles
    # (AAVE updates every few hours, GMX/ARB/LINK less frequent) have no AnswerUpdated
    # in that window → _last_http_confirmed_price[asset] stays 0 until the next natural
    # oracle update. Gate 12b checks _last_confirmed_p > 0; when it's 0, the CDN
    # soft-block inclusion guard is blind for that asset → WS delivery from soft-block
    # triggers fire before oracle commitment → not_liquidatable revert (AAVE/USDC/USDT
    # incidents 2026-06-02). Fix: fetch latestRoundData once for every feed at startup
    # so gate 12b is armed immediately after first blocks scan.
    # le-base dry-run finding (2026-08-12): config.CHAINLINK_LATEST_ANSWER_ONLY feeds
    # (Aave Price-Cap-Adapters) revert on latestRoundData() unconditionally — they only
    # implement the legacy latestAnswer()+decimals() interface. Without this branch,
    # bootstrap silently never seeds set_onchain_round_seen for these assets (caught by
    # the except below and logged), which leaves Gate 12b permanently blind for them —
    # WS AnswerUpdated is also dead here (aggregator() fallback above uses the proxy addr,
    # which never emits it), so there is no "natural" event to recover later either.
    _BOOTSTRAP_ABI = [{
        "inputs": [], "name": "latestRoundData",
        "outputs": [
            {"name": "roundId",        "type": "uint80"},
            {"name": "answer",         "type": "int256"},
            {"name": "startedAt",      "type": "uint256"},
            {"name": "updatedAt",      "type": "uint256"},
            {"name": "answeredInRound","type": "uint80"},
        ],
        "stateMutability": "view", "type": "function",
    }, {
        "inputs": [], "name": "latestAnswer",
        "outputs": [{"name": "", "type": "int256"}],
        "stateMutability": "view", "type": "function",
    }, {
        "inputs": [], "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "stateMutability": "view", "type": "function",
    }]
    from config import LST_FEED_TO_ASSET as _LST_FEED_ASSET_BOOT
    from config import CHAINLINK_LATEST_ANSWER_ONLY as _ANSWER_ONLY_BOOT
    _boot_ok = 0
    for _agg_lower, _feed_sym in feed_map.items():
        try:
            _agg_c = w3.eth.contract(
                address=Web3.to_checksum_address(_agg_lower),
                abi=_BOOTSTRAP_ABI,
            )
            if _feed_sym in _ANSWER_ONLY_BOOT:
                _answer = _agg_c.functions.latestAnswer().call()
                _decimals = _agg_c.functions.decimals().call()
                _price_usd = _answer / (10 ** _decimals)
                if _price_usd > 0:
                    set_onchain_round_seen(_feed_sym, confirmed_price=_price_usd)
                    update_oracle_price(_feed_sym, _price_usd)
                    update_price(_feed_sym, _price_usd)
                    _boot_ok += 1
                continue
            _d = _agg_c.functions.latestRoundData().call()
            _composite = _LST_FEED_ASSET_BOOT.get(_feed_sym)
            if _composite:
                _ratio = _d[1] / 1e18
                from cache.price_cache import get_oracle_price as _gop_b, get_price as _gp_b
                _weth_p = _gop_b("WETH") or _gp_b("WETH") or 0.0
                if _ratio > 0 and _weth_p > 0:
                    set_onchain_round_seen(_composite, confirmed_price=_ratio * _weth_p)
                    _boot_ok += 1
            else:
                _price_usd = _d[1] / chainlink_scale(_feed_sym)
                if _price_usd > 0:
                    set_onchain_round_seen(_feed_sym, confirmed_price=_price_usd)
                    # P1-BOOTSTRAP-FIX (v2.16): also seed oracle_price_cache + price_cache
                    # so LST composite feeds processed later in this loop can read
                    # get_oracle_price("WETH"). Without this, oracle_price_cache["WETH"]=0.0
                    # at bootstrap time → _weth_p=0.0 → all LST feeds silently skip →
                    # _last_http_confirmed_price["wstETH/rETH/weETH"] stays 0.0 → Gate 12b
                    # blind for LST assets until first natural oracle_tx_worker poll event.
                    update_oracle_price(_feed_sym, _price_usd)
                    update_price(_feed_sym, _price_usd)
                    _boot_ok += 1
        except Exception as _boot_exc:
            print(f"[ORACLE_TX] bootstrap latestRoundData failed for {_feed_sym}: {_boot_exc}")
    print(f"[ORACLE_TX] bootstrapped _last_http_confirmed_price for {_boot_ok}/{len(feed_map)} feeds")

    # Max blocks per getLogs — was 1800, caused 413 errors (response too large).
    # Reduced to 500 (ШАГ 5 fix): covers ~2 minutes of catch-up at 4 blocks/s.
    # Normal operation: ~20 blocks per 5s poll — well within limit.
    # Cap only fires when worker falls behind (e.g. after RPC failure).
    _MAX_SCAN_RANGE = 500
    _RESCAN_OVERLAP = 2   # blocks re-queried each poll (see safe_to_block comment below)
    from services import local_head as _local_head   # LH (02.11)
    _lh_seen = [0, 0.0]                               # LH: последняя голова потока и когда пришла

    # Initialize — retry until block_number succeeds so last_block is never 0.
    last_block = 0
    while last_block == 0 and not KILL_EVENT.is_set():
        try:
            _acquire_slot()
            last_block = max(1, w3.eth.block_number - 10)
        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3(e)
            KILL_EVENT.wait(timeout=2)

    while not KILL_EVENT.is_set():
        _health.heartbeat("oracle_tx_worker")
        _check_decode_health()   # P2 #25: silent-decode-death watchdog
        _ws_lead_watchdog(w3, feed_map)   # FIX-1.5: ws_lead stuck detector (30s throttle)
        if _merged_live():
            # OM: логи приносит oracle_logs_loop — ждём на очереди (без лишних 250 мс), свой RPC не трогаем.
            try:
                batch = [_merge_q.get(timeout=ORACLE_TX_SCAN_SEC)]
            except _queue.Empty:
                batch = []
            while True:
                try:
                    batch.append(_merge_q.get_nowait())
                except _queue.Empty:
                    break
            for log in batch:
                _process_oracle_log(log, feed_map, _LST_FEED_TO_ASSET)
            _merge_state["processed"] = _merge_state.get("processed", 0) + len(batch)
            _report_merge()
            with _merge_lock:
                last_block = max(last_block, _merge_state["to"])   # возврат к своему опросу — с этого места
            _local_head.note("oracle_tx:merged")
            continue
        _report_merge()
        KILL_EVENT.wait(timeout=ORACLE_TX_SCAN_SEC)
        if KILL_EVENT.is_set():
            break
        if _otx["idx"] != 0 and time.time() - _otx["at"] >= _so._head_retry_sec(_otx_pool[_otx["idx"]]):
            w3 = get_cold_w3()   # R8: возврат к голове (KT: с ключа — через 15 с)

        # LH (02.11): голова из потока newHeads — без eth_blockNumber на 4 Гц (getLogs и так только на новом блоке).
        _lh = _local_head.sealed_head("oracle_tx")
        if _lh and _lh != _lh_seen[0]:
            _lh_seen[0], _lh_seen[1] = _lh, time.monotonic()
        try:
            if _lh:
                current_block = _lh
            else:
                _acquire_slot()
                current_block = w3.eth.block_number
                _rpc_track.record("blockNumber", "oracle_tx_worker")
        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3(e)
            print(f"[ORACLE_TX] blockNumber error: {_mask_urls(e)[:200]}")
            continue

        # HJ (13.11): last_block с ложной головы потока (чужая цепь) — впереди цепи; без сброса опрос молчал бы.
        if last_block > current_block + int(getattr(config, "ORACLE_LAST_BLOCK_AHEAD_RESET", 150)):
            print(f"[ORACLE_TX] ⚠️ HJ: last_block {last_block} впереди головы {current_block} на "
                  f"{last_block - current_block} блоков — сброс на голову")
            last_block = current_block

        if current_block <= last_block and not (
                _lh and time.monotonic() - _lh_seen[1] <= float(getattr(config, "ORACLE_LOGS_RESCAN_WINDOW_SEC", 0.8))):
            continue   # LH: в окне после нового блока — перескан (узел мог не проиндексировать голову потока)

        # Re-scan overlap: the previous poll's last 2 blocks are queried again so a
        # replica that had not indexed the head yet costs latency, not a lost round.
        # _process_oracle_log dedups by round_id, so re-delivery is a no-op.
        from_block = max(1, last_block + 1 - _RESCAN_OVERLAP)

        # Cap range — prevents 413 if last_block fell behind (e.g. after many blockNumber failures)
        if current_block - from_block > _MAX_SCAN_RANGE:
            from_block = current_block - _MAX_SCAN_RANGE

        # Base (2026-08-11, Phase 6 подсессия 2/2): scan to the head itself.
        # This was `current_block - 4`, a guard against arb1's CDN streaming "soft"
        # blocks 3-4 ahead of committed state — an Arbitrum-only artifact (~1s there).
        # Base's sequencer is the only builder and eth_blockNumber returns sealed
        # blocks, so the same constant meant confirming every oracle round 4 blocks =
        # **8 seconds** late, which on this chain is the whole competitive window.
        # The soft-block risk it guarded against (firing before the oracle update is
        # committed → inclusion<0 → not_liquidatable) is instead handled here by
        # reading only sealed blocks and by keeping the preconfirmed Flashblocks view
        # in a separate, explicitly non-authoritative path (services/flashblocks_feed.py).
        safe_to_block = current_block
        if safe_to_block < from_block:
            continue
        # OLR (13.11): окно под потолок узла (blastapi ≤10 блоков) — догон кусками со следующих опросов
        safe_to_block = _so.logs_range_to(_otx_pool[_otx["idx"]], from_block, safe_to_block)

        with _lock:
            _stats["scans"] += 1

        # Single getLogs for all feeds simultaneously
        try:
            _acquire_slot()
            logs, scanned_to = _get_logs(w3, {
                "fromBlock": from_block,
                "toBlock":   safe_to_block,
                "address":   feed_addresses,
                "topics":    [[_ANSWER_UPDATED_TOPIC]],
            })
            _rpc_track.record("getLogs", "oracle_tx_worker")
            last_block = scanned_to  # may be < current_block if range was halved
        except Exception as e:
            if _lh and _local_head.is_ahead_error(str(e)):
                _local_head.note("oracle_tx:ahead")   # LH: узел ещё не видит голову потока — без ротации
                continue
            if on_cold_429(e):
                w3 = get_cold_w3(e)
            print(f"[ORACLE_TX] getLogs error: {_mask_urls(e)[:200]}")
            continue

        for log in logs:
            _process_oracle_log(log, feed_map, _LST_FEED_TO_ASSET)

    print("[ORACLE_TX] stopped")


def _decode_ratio_from_topic(topic) -> float:
    """Decode 1e18-decimal ratio (wstETH_ETH/rETH_ETH/weETH_ETH AnswerUpdated)."""
    if isinstance(topic, bytes):
        raw = int.from_bytes(topic, byteorder="big", signed=False)
    elif isinstance(topic, int):
        raw = topic
    else:
        raw = int(str(topic), 16)
    if raw >= (1 << 255):
        raw -= (1 << 256)
    return raw / 1e18


def _process_oracle_log(log: dict, feed_map: dict[str, str], lst_feed_to_asset: dict[str, str]) -> None:
    """Process a single AnswerUpdated event log.

    Two paths:
      - USD feed (WETH/WBTC/...): decode 1e8, set round_seen+update_oracle_price+notify
        for the asset directly, then run pre-signal detector for watchlist scanning.
      - LST ratio feed (wstETH_ETH/rETH_ETH/weETH_ETH): decode 1e18 ratio, compute
        composite USD = ratio × oracle(WETH), set round_seen+update_oracle_price+notify
        for COMPOSITE asset (wstETH/rETH/weETH). No pre-signal detector (watchlist
        is keyed by composite asset name, not feed name).
    """
    try:
        feed_addr  = log.get("address", "").lower()
        feed_sym   = feed_map.get(feed_addr)
        if not feed_sym:
            return

        topics = log.get("topics", [])
        if len(topics) < 3:
            return

        round_id = _decode_round_id_from_topic(topics[2])

        # Deduplicate: skip already-processed rounds (lock guards MT future refactor)
        with _lock:
            prev_round = _last_round.get(feed_addr, 0)
            if round_id <= prev_round:
                return
            _last_round[feed_addr] = round_id
            _stats["updates_detected"] += 1

        # ── LST ratio feed path ────────────────────────────────────────────
        composite_asset = lst_feed_to_asset.get(feed_sym)
        if composite_asset:
            ratio = _decode_ratio_from_topic(topics[1])
            if ratio <= 0:
                _bump_stat("decode_fail")   # P2 #25
                return
            weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
            if weth_p <= 0:
                return
            composite_usd = ratio * weth_p
            try:
                # BUG-GATE12B-POISON: pass the on-chain confirmed price explicitly so
                # Gate 12b's _last_http_confirmed_price is not snapshotted from the
                # pending-write oracle_price_cache.
                set_onchain_round_seen(composite_asset, time.time(),
                                       confirmed_price=composite_usd)
            except Exception:
                _bump_stat("round_seen_err")   # P2 #25
            try:
                if update_oracle_price(composite_asset, composite_usd, round_id=round_id):
                    update_price(composite_asset, composite_usd)
                    notify_update(composite_asset)
                    print(
                        f"[ORACLE_TX] {composite_asset} (LST) round={round_id} "
                        f"ratio={ratio:.6f} × WETH=${weth_p:.2f} = ${composite_usd:.4f}"
                    )
            except Exception:
                _bump_stat("oracle_update_err")   # P2 #25
            return  # no pre-signal detector for LST ratio (watchlist scan is meaningless)

        # ── USD feed path ──────────────────────────────────────────────────
        asset = feed_sym
        new_price = _decode_price_from_topic(topics[1], chainlink_scale(feed_sym))
        if new_price <= 0:
            _bump_stat("decode_fail")   # P2 #25
            return

        # FIX-2026-05-14-P3: feed dynamic-margin signal in price_cache. We use the
        # detection wall-clock (not the block timestamp) — this is at most
        # ORACLE_TX_SCAN_SEC stale, which biases the lead estimate upward and only
        # over-protects the gate. Cheaper than another get_block round-trip.
        try:
            # BUG-GATE12B-POISON: new_price is decoded from the on-chain AnswerUpdated
            # event (getLogs only returns mined blocks) — pass it explicitly so Gate 12b
            # is not poisoned by the pending calldata price already in oracle_price_cache.
            set_onchain_round_seen(asset, time.time(), confirmed_price=new_price)
        except Exception:
            _bump_stat("round_seen_err")   # P2 #25

        # BUG-WS_LEAD_LST (2026-06-05): _oracle_updated_ts["weETH"] is set every time
        # price_worker computes a composite weETH price from a WETH oracle tick, but
        # _onchain_round_seen_ts["weETH"] only updates when the weETH_ETH ratio oracle
        # fires (rarely — peg is stable). This makes ws_lead("weETH") grow without bound
        # between ratio oracle events, permanently blocking gate 16 for weETH/WETH and
        # other WETH-derived correlated pairs.
        # FIX-WETH-LST-SYNC (2026-06-11): копипаста заменена единым хелпером —
        # confirmed_price теперь ratio × on-chain WETH (new_price), а не кэшевый
        # composite, который мог быть посчитан по pending WETH (P2, Gate 12b).
        if asset == "WETH":
            try:
                confirm_weth_derived_round_seen(new_price)
            except Exception:
                pass

        # BUG-83-I (2026-05-16): Update oracle_price_cache directly from confirmed on-chain
        # getLogs data. Closes 2+ minute WS-lag gap where sniper oracle gate stays blocked
        # despite oracle having already confirmed on-chain (seen: 16:42→16:44 for WETH round=140575).
        # Safe: getLogs only returns blocks that have already been included; monotonic roundId
        # guard in update_oracle_price() prevents rollback to an older round.
        try:
            if update_oracle_price(asset, new_price, round_id=round_id):
                update_price(asset, new_price)
                notify_update(asset)
        except Exception:
            _bump_stat("oracle_update_err")   # P2 #25

        # Scan both collateral-side and debt-side watchlists for this asset.
        wl_positions   = get_positions(asset)
        debt_positions = get_positions_by_debt(asset)
        signals_coll   = detect_from_oracle_update(asset, new_price, wl_positions)
        signals_debt   = detect_from_oracle_debt_update(asset, new_price, debt_positions)
        signals        = signals_coll + signals_debt

        # Queue high-risk borrowers for immediate on-chain HF verification.
        # Throttle to top 5 by predicted_hf proximity — prevents GIL burst when
        # oracle_tx_worker queues 17-22 positions simultaneously, which triggers
        # parallel Multicall3 calls in position_breakdown_worker and blocks
        # decision_worker for ~100ms (GIL contention).
        at_risk_signals = sorted(
            [s for s in signals if s.borrower and s.score > 35.0 and s.predicted_hf < 1.10],
            key=lambda s: s.predicted_hf,
        )[:5]
        at_risk = [s.borrower for s in at_risk_signals]
        if at_risk:
            add_addresses(at_risk, priority=PRIORITY_HOT)  # BUG-86: was COLD default
            with _lock:
                _stats["borrowers_queued"] += len(at_risk)

        liquidatable = [s for s in signals if s.is_liquidatable]
        near_liq     = [s for s in signals if s.is_near_liquidatable]

        # BUG-83-H (2026-05-16): Debt oracle price change (any direction) invalidates the
        # cached liq_price for collateral-side positions that carry this asset as debt.
        # Example: WBTC drops → liq_price for WETH/WBTC falls → sniper oracle gate passes
        # with stale liq_price → guaranteed revert (seen: 16:44:48 0x55996aB2 WETH/WBTC).
        # Fix: queue ALL watchlist positions where this asset is the DEBT for immediate
        # hot breakdown so liq_price is refreshed before sniper evaluates.
        if debt_positions:
            _h_requeue = [
                b for b, p in debt_positions.items()
                if b and getattr(p, "debt_price_at_breakdown", 0.0) > 0
            ]
            if _h_requeue:
                add_addresses(_h_requeue[:20], priority=PRIORITY_HOT)

        with _lock:
            _stats["liquidatable_pre"] += len(liquidatable)

        # Emit ORACLE_PRE_UPDATE to event_bus
        event = {
            "type":        ORACLE_PRE_UPDATE,
            "asset":       asset,
            "new_price":   new_price,
            "round_id":    round_id,
            "block":       log.get("blockNumber", 0),
            "pre_signals": len(signals),
            "pre_signals_collateral": len(signals_coll),
            "pre_signals_debt": len(signals_debt),
            "liquidatable": len(liquidatable),
            "near_liq":    len(near_liq),
            "ts":          time.time(),
        }
        publish(event)

        with _lock:
            _stats["signals_emitted"] += 1
            _last_update.clear()
            _last_update.update(event)

        # Log to DB (best-effort)
        try:
            _db.insert_orderflow_signal(
                signal_type = "oracle",
                asset       = asset,
                details     = f"price={new_price:.4f} round={round_id}",
                pre_signals = len(signals),
                borrower    = None,
            )
        except Exception:
            pass

        if signals:
            print(
                f"[ORACLE_TX] {asset} round={round_id} price={new_price:.4f} "
                f"signals={len(signals)} "
                f"(coll={len(signals_coll)} debt={len(signals_debt)}) "
                f"liq={len(liquidatable)} queued={len(at_risk)}"
            )

    except Exception as e:
        _bump_stat("process_log_err")   # P2 #25
        print(f"[ORACLE_TX] process_log error: {e}")
