"""
Sniper Receipt Collector — async receipt handling for sniper_loop txs.

Sniper loop is fire-and-forget: it broadcasts raw_tx and moves on.
This module runs in a separate thread, collecting receipts and handling:
  - nonce_hint update (increment on success, reset on revert)
  - execution_state clear (remove borrower from executing set)
  - cooldown on revert (fast retry up to 2x, then exponential backoff)
  - DB logging (insert_execution + update forensics)
  - TG notification (success/revert)

Sniper Evolution additions (Plan 10):
  - Fast retry after revert (ШАГ 5): up to 2 retries before cooldown.
  - Forensics update (ШАГ 7): update execution_attempts with status/block/reason.
  - Nonce reset (ШАГ 9): reset on FAIL/TIMEOUT (nonce not consumed); NOT on confirmed revert (nonce IS consumed on Arbitrum).

Sniper Dominance additions (Plan 11):
  - Cooldown cleanup (ШАГ 1): periodic purge of expired cooldowns every 60s.
  - Second retry (ШАГ 2): 2 retries before cooldown (was 1).
  - Exact nonce tracking (ШАГ 7): PendingTx carries allocated nonce for precise reset.

Audit09 additions:
  - winning_url in PendingTx: RPC that returned tx_hash first (fastest ACK).
  - inclusion_ms stored in DB: time from tx send to block inclusion (sequencer delivery latency).
  - rpc_state_cache.record_inclusion(): feeds per-RPC real delivery stats for Smart Routing.

HOT P1 #4 (2026-05-30) — HOT/COLD split to de-serialize the cascade receipt path:
  - The single receipt thread (HOT) now does ONLY what unblocks the next fire and
    keeps state correct: wait_for_receipt, clear_execution, nonce-resync, presigned
    invalidate, classify (cooldown tier), cooldown/blacklist mutations, in-memory stats.
  - All forensic / notification work (competitor getLogs, DB insert/forensics, TG,
    event_bus, record_inclusion) is offloaded to a dedicated ThreadPoolExecutor
    (_cold_pool) so a cascade is no longer serialized behind getLogs+DB+TG.
  - State mutations (cooldown/nonce/blacklist/retry dicts) stay on the single HOT
    thread → NO new locks required. The cold pool only does idempotent forensic work
    (DB rows keyed by attempt_id) + outward notifications.
  - Receipt-w3 (HOT) uses a short request timeout (6s) so a single hung poll cannot
    stall the thread for 15s; cold workers keep the longer 15s timeout (тяжёлые getLogs).
"""

import re
import concurrent.futures
import queue
import threading
import time
from dataclasses import dataclass, field

from web3 import Web3

import config
import db.database as db
from services import base_time as _base_time   # С4b: длина блока до/после Denim (только ahead_ms)
from cache.execution_state import clear_execution, reset_nonce, get_nonce_hint, advance_nonce_from_chain
from cache.sniper_stats import record_outcome as _record_outcome
from cache import pre_event_state as _pre_event_state
from core.execution_paths import (EXEC_PATH_SNIPER_LOOP, EXEC_PATH_PROTOCOL_MORPHO,
                                  EXEC_PATH_PROTOCOL_MOONWELL)


@dataclass
class PendingTx:
    tx_hash: str
    borrower: str
    collateral_symbol: str
    debt_symbol: str
    expected_profit: float
    hf: float
    sent_at: float
    raw_tx: bytes
    path: str = EXEC_PATH_SNIPER_LOOP
    attempt_id: int | None = None
    nonce: int = -1          # Plan 11 ШАГ 7: exact allocated nonce for precise reset on revert
    winning_url: str = ""    # Audit09: RPC that returned tx_hash first (for inclusion tracking)
    broadcast_error: str = ""
    tx_send_ms: float | None = None
    oracle_price_at_send: float | None = None
    liq_price_at_send: float | None = None
    oracle_gate_ratio: float | None = None
    debt_to_cover_usd: float = 0.0   # for EXECUTION_SUCCESS → backrun/cascade workers
    liq_bonus: float = 0.05          # for EXECUTION_SUCCESS → backrun/cascade workers
    trigger_reason: str = "standard" # signal quality: "standard"|"oracle_lag"|"cache_drift"
    liq_price_age_s: float = 0.0     # seconds since liq_price was last refreshed from on-chain
    operator_address: str = ""       # #12 (2026-05-30): extra-EOA operator that signed this TX.
                                     # Empty = primary (Ohio, shared nonce). Set = route nonce
                                     # resync to operator_pool BY ADDRESS, not the shared hint.
    batch_borrowers: list = field(default_factory=list)
                                     # FIX-1.3 (2026-06-10): non-primary члены batch TX
                                     # (liquidateManyBalancer). Их claims теперь живут до
                                     # receipt — освобождаются в _finalize_batch_extras()
                                     # на всех терминальных путях (success/revert/timeout/fail).


_pending: queue.Queue = queue.Queue()

# HOT P1 #4: cold forensic/notification pool. The HOT receipt thread submits the
# tail of each receipt (DB writes, TG, competitor getLogs, event_bus, record_inclusion)
# here so it can return to draining _pending immediately. Each cold worker gets its
# OWN w3 via thread-local (_get_cold_w3) — the HOT w3 is never shared with the pool.
_cold_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="receipt_cold"
)
_cold_tls = threading.local()

# Cooldown on revert — shared with sniper_loop
_cooldowns: dict[str, float] = {}
_COOLDOWN_BASE_SEC = 30.0
_COOLDOWN_MAX_SEC = 600.0
_CLEANUP_INTERVAL = 60.0   # Plan 11 ШАГ 1: purge expired cooldowns every 60s
_MAX_RETRIES = 2            # Plan 11 ШАГ 2: allow 2 fast retries before cooldown
_consecutive_reverts: dict[str, int] = {}

# Asset-level pool exhaustion (Audit24 Fix-A1):
# When Aave collateral reserve reaches 100% utilization (Panic(0x11)), ALL borrowers
# with that collateral will fail until utilization drops. Track per-asset block time
# so sniper_loop can skip entire asset instead of burning gas on every HOT position.
_asset_pool_exhausted: dict[str, float] = {}   # collateral_symbol → unblock_ts
_POOL_EXHAUSTED_COOLDOWN = 6 * 3600.0          # 6h — typical utilization rebalance window

# 2026-05-04 — when reactive block was set (after real pool_no_liquidity revert).
# Used by util_monitor's early-unblock logic to enforce a minimum hold time before
# clearing reactive blocks. Prevents the race where util drops back to 0% within
# the same poll cycle (transient spike on thin reserves like weETH/tBTC/rETH).
_asset_reactive_set_at: dict[str, float] = {}  # symbol → ts when reactive block was set

# ── FIX-1.4 (2026-06-10): batch pair-level revert guard ──────────────────────
# Batch-реверт не атрибутируется конкретному члену (виновником может быть любой
# из N) — primary больше не получает NOT_LIQ_BLOCK (см. _process_receipt). Чтобы
# группа не пересобиралась и не ревертила в цикле (новый primary каждые 15s),
# 3 batch-реверта по одной паре coll/debt за 10 мин → пауза batch для пары 10 мин.
# Single-fire при этом продолжает работать (с полным gate chain + blacklist).
_batch_pair_reverts: dict[str, list] = {}          # "coll/debt" → [ts, ...]
_batch_pair_blocked_until: dict[str, float] = {}   # "coll/debt" → unblock ts
_BATCH_PAIR_REVERTS_N   = 3
_BATCH_PAIR_WINDOW_SEC  = 600.0
_BATCH_PAIR_BLOCK_SEC   = 600.0


def record_batch_pair_revert(coll_symbol: str, debt_symbol: str) -> bool:
    """FIX-1.4: записать batch-реверт пары; True если пара заблокирована для batch."""
    key = f"{coll_symbol}/{debt_symbol}"
    now = time.time()
    hits = [t for t in _batch_pair_reverts.get(key, []) if now - t < _BATCH_PAIR_WINDOW_SEC]
    hits.append(now)
    _batch_pair_reverts[key] = hits
    if len(hits) >= _BATCH_PAIR_REVERTS_N:
        _batch_pair_blocked_until[key] = now + _BATCH_PAIR_BLOCK_SEC
        _batch_pair_reverts[key] = []
        return True
    return False


def is_batch_pair_blocked(coll_symbol: str, debt_symbol: str) -> bool:
    """FIX-1.4: пара на паузе для batch после серии batch-ревертов."""
    return _batch_pair_blocked_until.get(f"{coll_symbol}/{debt_symbol}", 0.0) > time.time()


def _finalize_batch_extras(item: "PendingTx", outcome: str) -> None:
    """FIX-1.3 (2026-06-10): claim lifecycle extra-членов batch TX.

    До фикса claims extras снимались в _fire_batch_forensics_coro сразу после
    broadcast (~0.85s), пока batch TX ещё в полёте → single-fire следующего тика
    стрелял в тех же заёмщиков вторым nonce; после успешного batch extras
    оставались в watchlist с HF<1 без cooldown → серия выстрелов в уже
    ликвидированные нами же позиции (до 30s до LiquidationCall-poll).

    Все исходы (success/revert/timeout/fail): clear_execution + 10s cooldown +
    HOT requeue — breakdown пересчитает позицию (эвикт если ликвидирована,
    свежий precompute если жива). Без blacklist (FIX-1.4: вина не атрибутируется).
    """
    extras = getattr(item, "batch_borrowers", None) or []
    if not extras:
        return
    now = time.time()
    for _eb in extras:
        try:
            clear_execution(_eb)
        except Exception:
            pass
        _cooldowns[_eb] = now + 10.0
        _consecutive_reverts.pop(_eb, None)
        _retry_count.pop(_eb, None)
        try:
            from cache import presigned_tx_cache as _ptc_be
            _ptc_be.invalidate(_eb)
        except Exception:
            pass
    try:
        from queues.positions_queue import add_addresses as _qadd_be, PRIORITY_HOT as _PHOT_BE
        _qadd_be(list(extras), priority=_PHOT_BE)
    except Exception:
        pass

# WARM P1 #14: guards mutations + serialization of the two dicts above. Two writer
# threads (aave_utilization_monitor._handle 5s early-unblock + this collector's
# pool_no_liquidity path) used to race json.dumps against [] = / pop() →
# RuntimeError: dictionary changed size during iteration (caught, but durability lost).
# Pattern mirrors cache/balancer_depth.py / cache/aggression_state.py: mutate under
# lock, snapshot a dict() copy under lock, then json.dumps the copy OUTSIDE the lock.
_asset_state_lock = threading.Lock()


def get_asset_pool_exhausted() -> dict[str, float]:
    """Return dict mapping collateral_symbol → unblock_ts for pool-exhausted assets."""
    return _asset_pool_exhausted


def get_asset_reactive_set_at(symbol: str) -> float | None:
    """Return ts when reactive block was set, or None. Used to enforce min hold time."""
    return _asset_reactive_set_at.get(symbol)


def clear_asset_reactive_set_at(symbol: str) -> None:
    with _asset_state_lock:          # WARM P1 #14
        _asset_reactive_set_at.pop(symbol, None)
    _persist_asset_pool_state()      # snapshots under lock internally — call OUTSIDE


def set_asset_pool_exhausted(symbol: str, unblock_ts: float, reactive: bool = False) -> None:
    """Set pool exhaustion block. reactive=True → also record set_at timestamp so
    util_monitor enforces a minimum hold period before allowing early unblock."""
    with _asset_state_lock:          # WARM P1 #14
        _asset_pool_exhausted[symbol] = unblock_ts
        if reactive:
            _asset_reactive_set_at[symbol] = time.time()
    _persist_asset_pool_state()


def clear_asset_pool_exhausted(symbol: str) -> None:
    """Early-clear pool exhaustion block when utilization recovers. No-op if not set.
    Also clears the reactive set_at marker so a future reactive set starts fresh."""
    with _asset_state_lock:          # WARM P1 #14
        _asset_reactive_set_at.pop(symbol, None)
        _asset_pool_exhausted.pop(symbol, None)
    _persist_asset_pool_state()


# FIX-2026-05-14-P3: persist pool_exhausted state across restarts.
# 0x1A557354 weETH/WETH triggered pool_no_liquidity reverts 3× (May 4 02:03, May 4 10:06,
# May 5 22:52) burning ~$0.05 gas + signalling our intent each time. The 6h asset-level
# cooldown was in-memory only; service restarts cleared it and we re-tried into the same
# revert. JSON-blob the dict to scanner_state so the cooldown survives restarts.
_POOL_EXHAUSTED_STATE_KEY = "asset_pool_exhausted_json_v1"


def _persist_asset_pool_state() -> None:
    try:
        import json as _json
        import db.database as _db
        # WARM P1 #14: snapshot a dict() copy under lock so json.dumps iterates an
        # immutable local — no "dictionary changed size during iteration". Lock is
        # NOT held during the DB write (no reentrancy: callers release before calling).
        with _asset_state_lock:
            payload = {
                "pool_exhausted": dict(_asset_pool_exhausted),
                "reactive_set_at": dict(_asset_reactive_set_at),
            }
        _db.set_scanner_state(_POOL_EXHAUSTED_STATE_KEY, _json.dumps(payload))
    except Exception as _e:
        print(f"[RECEIPT] persist pool_exhausted state failed: {_e}")


def restore_asset_pool_state() -> None:
    """Reload pool-exhausted blocks from scanner_state at startup.
    Drops entries whose unblock_ts has already passed."""
    try:
        import json as _json
        import db.database as _db
        raw = _db.get_scanner_state(_POOL_EXHAUSTED_STATE_KEY)
        if not raw:
            return
        data = _json.loads(raw)
        now = time.time()
        restored = 0
        # WARM P1 #14: mutate + iterate the dicts under lock (worker threads may already
        # be live during startup restore).
        with _asset_state_lock:
            for sym, ts in (data.get("pool_exhausted") or {}).items():
                try:
                    ts_f = float(ts)
                except (TypeError, ValueError):
                    continue
                if ts_f > now:
                    _asset_pool_exhausted[sym] = ts_f
                    restored += 1
            for sym, ts in (data.get("reactive_set_at") or {}).items():
                try:
                    ts_f = float(ts)
                except (TypeError, ValueError):
                    continue
                if sym in _asset_pool_exhausted:
                    _asset_reactive_set_at[sym] = ts_f
            _restored_summary = ", ".join(
                f"{s}({(_asset_pool_exhausted[s]-now)/3600:.1f}h)"
                for s in _asset_pool_exhausted
            )
        if restored:
            print(
                f"[RECEIPT] restored {restored} pool_exhausted blocks from scanner_state: "
                + _restored_summary
            )
    except Exception as _e:
        print(f"[RECEIPT] restore pool_exhausted state failed: {_e}")


# Fast retry tracking — how many retries each borrower has used this cycle
_retry_count: dict[str, int] = {}
_last_cleanup: float = 0.0

_LIQUIDATION_CALL_TOPIC = "0x" + Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()
# Morpho Blue core (D1): Liquidate(Id indexed id, address indexed caller,
# address indexed borrower, uint256 repaidAssets, uint256 repaidShares,
# uint256 seizedAssets, uint256 badDebtAssets, uint256 badDebtShares).
# Тот же топик считает services/morpho_discovery.py — держать в синхроне.
_MORPHO_LIQUIDATE_TOPIC = "0x" + Web3.keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
).hex()

# FIX-2.3 (2026-06-10): селектор getUserAccountData для post-revert re-verify.
_GAAD_SELECTOR_RC = Web3.keccak(text="getUserAccountData(address)")[:4]

# FIX-2.3: лимит re-arm'ов. Классификатор (gas<100k → not_liquidatable) может
# редко промахнуться (например MustNotLeaveDust): тогда re-verify видит HF<1,
# но fire детерминированно ревертит → цикл fire/re-arm каждые ~2s. Кап: не больше
# _STILL_LIQ_REARM_N re-arm'ов за _STILL_LIQ_REARM_WINDOW_SEC, дальше — обычный
# blacklist-путь (NOT_LIQ_BLOCK).
_still_liq_rearms: dict[str, list] = {}   # borrower → [ts, ...]
_STILL_LIQ_REARM_N = 3
_STILL_LIQ_REARM_WINDOW_SEC = 60.0


def _still_liq_rearm_allowed(borrower: str) -> bool:
    now = time.time()
    hits = [t for t in _still_liq_rearms.get(borrower, []) if now - t < _STILL_LIQ_REARM_WINDOW_SEC]
    if len(hits) >= _STILL_LIQ_REARM_N:
        _still_liq_rearms[borrower] = hits
        return False
    hits.append(now)
    _still_liq_rearms[borrower] = hits
    return True


def _batch_still_liq_rearm(w3: Web3, item: "PendingTx", borrower: str,
                           revert_category: str) -> list[str]:
    """FIX-BATCH-REARM (2026-07-19): FIX-2.3 re-verify и для batch-членов.

    Батч-ветка выходила ДО re-verify: «выстрелили до oracle» батчем стоил каждому
    члену полные 15s (GATE0_cooldown блокирует и single-fire), пока реально
    открывшуюся позицию забирал конкурент. Симметрия с single-путём: on-chain
    HF<1 СЕЙЧАС → cooldown 2s + seed onchain_hf (sweeper bypass FIX-2.1) +
    sniper_target. Кап общий с single (_still_liq_rearm_allowed, 3/60s) —
    детерминированный реверт члена (MustNotLeaveDust) не зациклит fire.
    Фантомную цену (инцидент 2026-07-18) re-verify отбивает сам: реальный HF>1
    → re-arm не происходит, 15s cooldown остаётся.

    Возвращает список re-arm'нутых адресов (для BATCH_REVERT-лога)."""
    if revert_category not in ("not_liquidatable", "contract_revert"):
        return []
    rearmed: list[str] = []
    for _mb in [borrower] + list(getattr(item, "batch_borrowers", None) or []):
        # Без path: батч бывает ТОЛЬКО у Aave (liquidateManyBalancer) — Morpho-гейт
        # никогда не заполняет batch_borrowers, сюда его item не доходит.
        _hf_mb = _reverify_onchain_hf(w3, _mb)
        if _hf_mb is None or not (0.0 < _hf_mb < 1.0) or not _still_liq_rearm_allowed(_mb):
            continue
        _cooldowns[_mb] = time.time() + 2.0
        rearmed.append(_mb)
        try:
            from cache.watchlist_cache import get_positions as _gp_bm
            from cache.position_cache import record_onchain_hf as _roh_bm
            _pos_bm = _gp_bm(item.collateral_symbol).get(_mb)
            if _pos_bm is not None:
                _roh_bm(_pos_bm, _hf_mb)
        except Exception:
            pass
        try:
            from cache.sniper_targets import add_target as _st_bm
            _st_bm(_mb, ttl=30)
        except Exception:
            pass
    return rearmed


def _reverify_morpho_hf(w3: Web3, borrower: str) -> float | None:
    """D1 (2026-08-14): Morpho-версия post-revert re-verify.

    Без неё вся защита FIX-2.3 на Base мертва: `_reverify_onchain_hf` спрашивает
    Aave `getUserAccountData`, а у Morpho-заёмщика позиции в Aave нет → HF=max(uint)
    → re-arm никогда не срабатывает → каждый проигранный «position is healthy»
    копится в NOT_LIQ_BLOCK (до 6h бана заёмщика). Ровно тот кейс, что стоил
    $10.4k на Ohio (0xD9CA02f2, аудит пролива 06-10), только на единственном
    живом здесь протоколе.

    Один Multicall3 (market + oracle + position) — тот же, что делает pre-fire
    confirm; HF берётся из его же state, вторым RPC не считается."""
    try:
        from cache import morpho_record_cache as _mrc
        record = _mrc.get(borrower)
        if not record:
            return None
        from services.morpho_positions_fetcher import MorphoPositionsFetcher
        verdict, _price, state = MorphoPositionsFetcher(w3, skip_throttle=True) \
            .confirm_liquidatable(borrower, record)
        if verdict is None:
            return None            # не смогли рассудить → как и раньше, без re-arm
        if state and state.get("hf") is not None:
            return float(state["hf"])
        # verdict False без state = позиция закрыта/погашена (кто-то нас опередил
        # целиком). Отдаём заведомо «здоровый» HF — вызывающий не должен взводить.
        return 999.0 if verdict is False else None
    except Exception:
        return None


def _reverify_onchain_hf(w3: Web3, borrower: str, path: str = "") -> float | None:
    """FIX-2.3: одиночный eth_call getUserAccountData после not_liquidatable реверта.

    Возвращает on-chain HF или None при ошибке RPC/декодирования. Выполняется на
    HOT receipt-треде (вне fire hot path) — один вызов ~50ms на RPC_RECEIPT/NATIVE.

    D1: на Morpho-пути читать Aave бессмысленно → уходим в _reverify_morpho_hf.
    MW-L3: на пути Moonwell — тоже не Aave; вердикт уже дала предпроверка контракта
    (MoonwellSkipped / ошибка), перепроверять нечем → None (как сбой чтения: re-arm не взводится)."""
    if path == EXEC_PATH_PROTOCOL_MORPHO:
        return _reverify_morpho_hf(w3, borrower)
    if path == EXEC_PATH_PROTOCOL_MOONWELL:
        return None
    try:
        pool_addr = getattr(config, "AAVE_POOL_ADDRESS", "")
        if not pool_addr:
            return None
        raw = w3.eth.call({
            "to":   Web3.to_checksum_address(pool_addr),
            "data": _GAAD_SELECTOR_RC + bytes.fromhex(borrower[2:].lower().zfill(64)),
        })
        if not raw or len(raw) < 6 * 32:
            return None
        return int.from_bytes(raw[5 * 32:6 * 32], "big") / 1e18
    except Exception:
        return None


def submit(pending: PendingTx) -> None:
    """Submit a pending tx for async receipt collection. Non-blocking."""
    _pending.put(pending)


def get_cooldowns() -> dict[str, float]:
    """Expose cooldown map for sniper_loop to read."""
    return _cooldowns


def set_cooldown(borrower: str, seconds: float) -> None:
    """Set explicit cooldown for borrower (e.g. after MISSED detection)."""
    _cooldowns[borrower] = time.time() + seconds


# ── FIX-2.6 (2026-06-10): pending-verify cooldown ─────────────────────────────
# debt_burn_scanner (WSS, real-time) при burn (repay ИЛИ чужая ликвидация) ставит
# 30s cooldown «до перепроверки» — закрывает окно 0.25–30s «выстрелов в труп»
# (HF в кэше <1, позиция уже ликвидирована конкурентом → not_liquidatable →
# самобан). Breakdown, подтвердив свежим getUserAccountData что HF<1 (позиция
# жива и ликвидируема), снимает ТОЛЬКО такой cooldown — обычные post-revert
# cooldown'ы не трогаются (set отличает их).
_pending_verify: set[str] = set()


def set_cooldown_pending_verify(borrower: str, seconds: float = 30.0) -> None:
    """FIX-2.6: cooldown до перепроверки позиции breakdown'ом (debt burn detected)."""
    _cooldowns[borrower] = time.time() + seconds
    _pending_verify.add(borrower)


def confirm_still_liquidatable(borrower: str) -> None:
    """FIX-2.6: breakdown подтвердил on-chain HF<1 → снять pending-verify cooldown."""
    if borrower in _pending_verify:
        _pending_verify.discard(borrower)
        _cooldowns.pop(borrower, None)


def _cleanup_cooldowns() -> None:
    """Purge expired cooldowns, consecutive_reverts and retry counts."""
    now = time.time()
    expired = [b for b, t in _cooldowns.items() if t <= now]
    for b in expired:
        del _cooldowns[b]
        _consecutive_reverts.pop(b, None)
        _retry_count.pop(b, None)
        _pending_verify.discard(b)   # FIX-2.6
    # FIX-2.3: re-arm окна старше _STILL_LIQ_REARM_WINDOW_SEC
    _sl_dead = [b for b, h in _still_liq_rearms.items()
                if not h or now - max(h) >= _STILL_LIQ_REARM_WINDOW_SEC]
    for b in _sl_dead:
        _still_liq_rearms.pop(b, None)


_receipt_idx: int = 0
_receipt_urls_cache: list = []


def _receipt_urls() -> list:
    """Упорядоченный список эндпоинтов receipt-пути.

    Порядок — по ЗАМЕРУ С VIRGINIA 2026-09-04 (Multicall3 eth_call, 12 последовательных
    + всплеск на 8 параллельных, т.е. нагрузка каскада):
        Chainstack  p50 10ms  p95 15ms  8/8
        publicnode  p50 16ms  p95 22ms  8/8
        blastapi    p50 22ms  p95 28ms  8/8
        Alchemy     0/12 — 429 Monthly capacity limit exceeded
    Alchemy оставлен ПОСЛЕДНИМ, а не удалён: квота месячная, при её обновлении он
    снова станет рабочим, и тогда ротация подхватит его сама."""
    global _receipt_urls_cache
    if _receipt_urls_cache:
        return _receipt_urls_cache
    raw = (getattr(config, "RPC_RECEIPT_URLS", "") or "").strip()
    if raw:
        seq = [u.strip() for u in raw.split(",")]
    else:
        seq = [getattr(config, "RPC_CHAINSTACK", ""),
               getattr(config, "RPC_PUBLICNODE", ""),
               getattr(config, "RPC_BLASTAPI", ""),
               getattr(config, "RPC_NATIVE", ""),
               getattr(config, "RPC_TENDERLY", "")]   # R4 27.09: RPC_RECEIPT (Alchemy) убран
    out = []
    for u in seq:
        # R3: env-список мимо _rpc_env — карантин по хосту применяем здесь.
        if u and u.startswith("http") and u not in out and not config._is_dead_rpc(u):
            out.append(u)
    if bool(getattr(config, "RECEIPT_ROTATE_ON_ERROR", False)):
        # BR15b/c: выделенный узел confirm — последним запасным (квитанций единицы в минуту).
        from workers.morpho_gate import _parse_confirm_override
        for _n, u in _parse_confirm_override(getattr(config, "MORPHO_CONFIRM_RESERVED_URLS", ""),
                                             host_quarantine=False):
            if u not in out:
                out.append(u)
    _receipt_urls_cache = out or [config.RPC_NATIVE or config.RPC_WARM]
    return _receipt_urls_cache


def _get_receipt_w3(timeout: int = 15, rotate: bool = False) -> Web3:
    """Get a Web3 instance for receipt polling.

    HOT P1 #4 Правка 2: timeout is parametrized. The HOT receipt thread uses a short
    timeout (6s) so a single hung HTTP poll cannot stall the thread for the full 15s
    (wait_for_transaction_receipt(timeout=5) does not interrupt an in-flight request).
    Cold workers keep the default 15s for heavy getLogs.
    2026-06-03: RPC_EXEC_PRECHECK (Alchemy) убран — arb1 CDN достаточен для 500ms poll.
    FIX-1.6 (2026-06-10): откат решения 06-03. Публичный arb1 на проливе 06-05 давил
    receipt-путь 429 (11,409 строк/сутки) → бот слеп к судьбе собственных TX
    (79 fires с неизвестным исходом). PRIMARY: RPC_RECEIPT (Alchemy, платный),
    fallback NATIVE — если env не задан, поведение прежнее.

    🔴 2026-09-04: та самая правка FIX-1.6 обернулась против себя. `RPC_RECEIPT or
    RPC_NATIVE` — СТАТИЧЕСКАЯ цепочка: она выбирает NATIVE, только если переменная
    ПУСТА. А Alchemy не пуст — он ЗАДАН и при этом отвечает
    `429 Monthly capacity limit exceeded` на каждый запрос (проверено одиночным
    вызовом с сервера 04.09). То есть receipt-путь был приколочен к мёртвому
    эндпоинту без единого фолбэка — ровно та слепота к судьбе собственных TX, ради
    лечения которой FIX-1.6 и вводился.

    Теперь — список с ротацией. `rotate=True` (вызывается из reconnect-точек
    receipt_collector_loop) переводит на следующий эндпоинт.
    """
    global _receipt_idx
    urls = _receipt_urls()
    if rotate and len(urls) > 1:
        _receipt_idx = (_receipt_idx + 1) % len(urls)
        print(f"[RECEIPT_COLLECTOR] переключаюсь на "
              f"{urls[_receipt_idx].split('//')[-1].split('/')[0]} "
              f"({_receipt_idx + 1}/{len(urls)})")
    url = urls[_receipt_idx % len(urls)]
    return Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": timeout}))


def _get_cold_w3() -> Web3:
    """Thread-local w3 for the cold pool — never share the HOT thread's w3 with the pool.
    HOT P1 #4: only used by _detect_competitor (getLogs) on the cold path."""
    w3 = getattr(_cold_tls, "w3", None)
    if w3 is None:
        w3 = _get_receipt_w3()
        _cold_tls.w3 = w3
    return w3


def _oog_threshold_for_batch(batch_n: int, path: str = "") -> int:
    """FIX-BATCH-OOG-DEAD-DECODE (2026-06-12): порог классификации swap_oog по
    РАЗМЕРУ батча. _est_gas в _try_execute_batch_aio = 100k + N*500k; OOG =
    gas_used ≥ 90% лимита. Заменяет мёртвый decode_transaction (нет в eth_account
    0.13.7 → fallback 900k → все батч-ревёрты x3-x5 ложно swap_oog → 24h).

    D1 (2026-08-14): Morpho-путь не батчится и живёт под СВОИМ лимитом
    (MORPHO_GAS_LIMIT=1.4M после Aerodrome-контракта v4), а не под
    GAS_LIMIT_LIQUIDATION=1.2M. Успешный файр через Aerodrome стоит 488–627k,
    через UniV3 947k — с общим порогом 900k нормальный дорогой revert (не OOG)
    ложно уходил бы в swap_oog → 24h блок заёмщика."""
    if path == EXEC_PATH_PROTOCOL_MORPHO:
        return int(getattr(config, "MORPHO_GAS_LIMIT", 1_400_000) * 0.90)
    if path == EXEC_PATH_PROTOCOL_MOONWELL:   # MW-L3: свой лимит, газ по плану (как v5)
        return int(getattr(config, "MOONWELL_GAS_LIMIT_MAX", 1_600_000) * 0.90)
    if batch_n >= 2:
        _gas_limit = 100_000 + batch_n * 500_000
    else:
        _gas_limit = getattr(config, "GAS_LIMIT_LIQUIDATION", 1_200_000)
    return max(900_000, int(_gas_limit * 0.90))


# Ключи, которые снимаются с транзакции перед реплеем через eth_call.
#
# READINESS #1 (fixplan 2026-08-14): список писался под legacy type-0, где ценовое поле
# ровно одно — `gasPrice`. С C1 Morpho-файр подписывается как type-2, и
# eth_getTransactionByHash отдаёт И `gasPrice` (эффективную), И `maxFeePerGas`/
# `maxPriorityFeePerGas`. geth такое сочетание отвергает ДО исполнения:
#   {'code': -32602, 'message': 'both gasPrice and (maxFeePerGas or maxPriorityFeePerGas) specified'}
# (проверено вживую на реальной type-2 tx из блока Base). В результате реплей всегда
# бросал исключение, `raw` был текстом ошибки RPC, а не revert-строкой контракта → ни одна
# Morpho-ветка ниже не матчилась, и «position is healthy» снова уходило в generic "revert"
# — то есть весь D1 был отменён фиксом C1 с другой стороны.
#
# Aave-путь не задет: там `gasPrice` в eth_call тоже не нужен — нода подставит свой.
# `yParity`/`blockTimestamp` — мусор подписи/блока, `accessList` безвреден, но не нужен.
_REPLAY_DROP_KEYS = (
    "nonce", "chainId", "hash", "blockHash", "blockNumber", "transactionIndex",
    "r", "s", "v", "type",
    "gasPrice", "yParity", "blockTimestamp", "accessList",
)


# ── H1 (2026-09-15): реплей не имеет права выдавать вердикт по ошибке RPC ──────
# Ответ узла авторитетен только если он ПРО КОНТРАКТ: либо eth_call прошёл («реверта
# нет»), либо пришло `execution reverted` с revert-данными. Всё остальное — 429,
# отставшая реплика (`block not found: 0x…`), отозванный ключ, таймаут, невалидные
# параметры — это ОТСУТСТВИЕ ответа, а не отрицательный ответ.
#
# Разбор 2026-09-15: шесть Morpho-ревертов подряд классифицировались как generic
# "revert", потому что реплей уходил на реплику, ещё не видевшую наш блок
# (`{'code': -32001, 'message': 'block not found: 0x30f7ddd'}`). Строки `block not
# found` не было в списке rpc_error-признаков ниже, и вердикт проваливался в
# `return "revert", reason` в самом хвосте цепочки. Каскадом отключалось всё, что
# висит на правильной категории: ветка «position is healthy» → not_liquidatable
# (D1), терминальность (вместо ретрая в пустоту), запись в `executions`
# (insert_execution живёт только в _cold_finalize_revert_final), а с ней и
# kill switch с форензикой конкурента.
#
# Это ТРЕТИЙ рецидив одного класса: READINESS #1 (gasPrice+maxFeePerGas → -32602)
# и D1 лечили ровно то же — ошибку транспорта, надетую на место revert-строки.
# Поэтому дискриминатор теперь один и положительный: «вижу признак контрактного
# ответа» вместо вечно неполного перечня способов сломаться.
_REVERT_ANSWER_MARKERS = (
    "execution reverted",   # geth/reth: и со строкой, и с пустыми данными ('0x')
    "VM execution error",   # OpenEthereum-совместимые узлы
    "Reverted 0x",
    "0x08c379a0",           # Error(string) selector — если узел отдал только данные
    "4e487b71",             # Panic(uint256) selector
)

# MWCE (13.11): custom error контракта web3 отдаёт ContractCustomError, чей str — кортеж данных
# `('0x88215f9c…', '0x88215f9c…')` без «execution reverted». 13.11 13:32 три ProfitTooLow Moonwell ушли в
# «rpc_error» (TG «сбой RPC»), хотя все три узла ответили одним и тем же ревертом → технический лосс, пауза MW.
_CUSTOM_ERROR_DATA = re.compile(r"^\(?'?0x[0-9a-fA-F]{8}")


def _is_contract_answer(exc: Exception, raw: str) -> bool:
    """Ответ контракта (авторитетно), а не сбой узла: тип исключения web3, маркер строки или данные ошибки."""
    try:
        from web3.exceptions import ContractLogicError
        if isinstance(exc, ContractLogicError):
            return True
    except Exception:
        pass
    if any(m in raw for m in _REVERT_ANSWER_MARKERS):
        return True
    low = raw.lower()
    if any(sel in low for sel in _MW_ERRORS):
        return True
    return bool(_CUSTOM_ERROR_DATA.match(raw.strip()))


# Сколько эндпоинтов максимум опрашиваем, прежде чем признать причину непрочитанной.
# Путь холодный (cold_pool), но не бесплатный: в каскаде это N ревертов × попытки.
_REPLAY_MAX_ENDPOINTS = 3
_REPLAY_TIMEOUT_SEC = 5


def _replay_once(w3: Web3, tx_hash: str, block_number) -> tuple[str, str]:
    """Один реплей tx через eth_call. Возвращает (verdict, raw):

        "no_revert" — узел исполнил вызов без реверта                (авторитетно)
        "reverted"  — контракт отреверлил, raw содержит строку/данные (авторитетно)
        "rpc"       — ответа нет: сбой узла/транспорта               (НЕ вердикт)
    """
    try:
        tx = w3.eth.get_transaction(tx_hash)
        call_tx = {k: v for k, v in dict(tx).items() if k not in _REPLAY_DROP_KEYS}
        w3.eth.call(call_tx, block_identifier=block_number)
        return "no_revert", ""
    except Exception as e:
        raw = str(e)
        if _is_contract_answer(e, raw):
            return "reverted", raw
        return "rpc", raw


def _replay_across_endpoints(w3: Web3, tx_hash: str, receipt) -> tuple[str, str]:
    """Реплей с переходом на другой эндпоинт, пока ответ не станет авторитетным.

    Первым идёт w3, которым уже читался receipt (он точно видел блок — иначе
    receipt'а бы не было; но у пула за одним URL может быть несколько реплик, и
    промах по реплике как раз и случился 15.09). Дальше — остальные из
    _receipt_urls() в порядке замеренной латентности, не более
    _REPLAY_MAX_ENDPOINTS попыток суммарно.
    """
    block_number = receipt.get("blockNumber")
    verdict, raw = _replay_once(w3, tx_hash, block_number)
    if verdict != "rpc":
        return verdict, raw

    first_raw = raw
    used = {str(getattr(getattr(w3, "provider", None), "endpoint_uri", "") or "")}
    for url in _receipt_urls():
        if len(used) >= _REPLAY_MAX_ENDPOINTS:
            break
        if url in used:
            continue
        used.add(url)
        host = url.split("//")[-1].split("/")[0]
        try:
            alt = Web3(Web3.HTTPProvider(
                url, request_kwargs={"timeout": _REPLAY_TIMEOUT_SEC}))
        except Exception:
            continue
        verdict, raw = _replay_once(alt, tx_hash, block_number)
        if verdict != "rpc":
            print(f"[RECEIPT_CLASSIFIER] реплей перечитан через {host} → {verdict}")
            return verdict, raw
        print(f"[RECEIPT_CLASSIFIER] реплей через {host} тоже без ответа: {raw[:100]}")

    return "rpc", first_raw


def _classify_revert(w3: Web3, tx_hash: str, receipt, path: str = "") -> tuple[str, str]:
    """Return (category, reason) for a confirmed sniper revert.

    M-1 (2026-05-23): gas-based pre-filter to skip the expensive eth_call replay
    in obvious cases. Each replay costs 200-500ms + Alchemy CU. In a cascade with
    20+ reverts that's 4-10s of latency + significant CU drain.

      gas_used >= 900_000  → swap_oog (inner pool OOG, structural)
      gas_used <  100_000  → pre-pool revert (Aave-side, almost always not_liquidatable)
      otherwise            → eth_call replay for precise classification

    D1 (2026-08-14): `path` включает Morpho-ветки. Обе газовые эвристики
    откалиброваны на РЕАЛЬНЫХ каскадах Aave (Ohio) и на Morpho неверны:
      • 900k — ниже штатного расхода Morpho-файра (488–947k) → порог берётся из
        MORPHO_GAS_LIMIT (см. _oog_threshold_for_batch);
      • <100k → not_liquidatable — на Morpho так ревертит только ПРЕ-флеш часть
        нашего контракта (EXPIRED / not operator), а «position is healthy»
        приходит уже после взятия флеша. Поэтому на Morpho-пути дешёвый revert
        идёт на replay, где строка читается точно.
    """
    is_morpho = path == EXEC_PATH_PROTOCOL_MORPHO
    # MW-L3: Moonwell ведёт себя как Morpho — порог OOG свой, дешёвый реверт (<100k) = пре-флеш
    # часть контракта (NotOperator и т. п.), а не «не ликвидируема» → только через реплей.
    is_mw = path == EXEC_PATH_PROTOCOL_MOONWELL
    gas_used = receipt.get("gasUsed", 0)
    if gas_used >= (_oog_threshold_for_batch(1, path) if (is_morpho or is_mw) else 900_000):
        # Heuristic: OOG happens deep in inner swap → ~1.1M gas. Detected here
        # without replay; receipt_collector then routes to swap_oog 24h block.
        return "revert", f"oog_pre_filter: gas={gas_used}"
    if 0 < gas_used < 100_000 and not is_morpho and not is_mw:
        # Aave-side pre-pool revert (e.g. HEALTH_FACTOR_NOT_BELOW_THRESHOLD or
        # MustNotLeaveDust). HF check runs early — gas <100k strongly correlates
        # with not_liquidatable per real Ohio cascade data.
        return "not_liquidatable", f"gas_pre_filter: gas={gas_used}"

    # H1 (2026-09-15): вердикт только по контрактному ответу; сбой узла = «не знаю».
    _verdict, raw = _replay_across_endpoints(w3, tx_hash, receipt)
    if _verdict == "no_revert":
        return "other", "no revert on replay"
    if _verdict == "rpc":
        # Причину не прочитали ни на одном эндпоинте. Категория честная: "rpc_error",
        # а не "revert" — ретраить по-прежнему можно, но техполомкой это не объявляется
        # и на терминальность/24h-блоки коллатераля не влияет.
        print(f"[RECEIPT_CLASSIFIER] причина не прочитана ни на одном эндпоинте "
              f"→ rpc_error: {raw[:160]}")
        return "rpc_error", f"replay unavailable: {raw[:140]}"

    print(f"[RECEIPT_CLASSIFIER] raw={raw[:200]}")
    reason = raw.split("execution reverted: ", 1)[-1].strip() if "execution reverted" in raw else raw[:160]

    if is_mw:
        _mw = moonwell_revert(raw)
        if _mw is not None:
            return _mw

    # ── Morpho Blue (D1, 2026-08-14) ─────────────────────────────────────
    # Ставится ПЕРВОЙ: строки ниже не пересекаются с Aave-ветками (Morpho core
    # ревертит require-строками из ErrorsLib, наш контракт — префиксом "FLP:"),
    # а Panic 0x11 на Morpho-пути значит совсем не то, что на Aave.
    #
    # "position is healthy" — ПРОИГРАННАЯ ГОНКА, а не техническая поломка. До фикса
    # падало в generic "revert" → шло и в consecutive-счётчик kill switch, и в
    # MAX_DAILY_LOSS_USD (core/kill_switch.py исключает оттуда только
    # not_liquidatable/competitor). То есть движок глушил бы сам себя обычными
    # проигрышами конкурентам.
    if "position is healthy" in raw:
        return "not_liquidatable", reason or "morpho: position is healthy"
    if "FLP:" in raw:
        # Наш контракт. Проверка "FL:" ниже эту строку НЕ ловит (в "FLP:" нет
        # подстроки "FL:") — до фикса весь Morpho-контракт уходил в generic.
        if "profit insufficient" in raw:
            # amountOutMinimum-эквивалент: своп вернул меньше, чем нужно на
            # repaid+premium+minProfit. Терминально — ретрай даст то же самое.
            return "swap_unprofitable", reason
        if "EXPIRED" in raw:
            # Дедлайн в calldata протух между подписью и включением. Ретраить
            # МОЖНО и нужно: следующий тик соберёт calldata заново (retryable
            # категория "revert", не contract_revert).
            return "revert", reason
        return "contract_revert", reason
    if is_morpho and ("Panic error 0x11" in raw or ("4e487b71" in raw and "0011" in raw)):
        # На Morpho underflow — это НЕ пустой резерв Aave, а over-repay:
        # position.borrowShares -= repaidShares уходит в минус (наш размер
        # больше долга). Ветка pool_no_liquidity ниже влепила бы ложный
        # asset-level блок коллатераля на 6h.
        return "contract_revert", "Panic(0x11): morpho over-repay (repaid > borrow)"
    if is_morpho and ("insufficient collateral" in raw or "insufficient liquidity" in raw):
        return "contract_revert", reason

    # Aave: HF not below threshold (position recovered before inclusion)
    if "0x930bb771" in reason or "HEALTH_FACTOR_NOT_BELOW_THRESHOLD" in reason:
        return "not_liquidatable", reason
    if "HEALTH_FACTOR_NOT_BELOW" in reason or reason.strip() == "36":
        return "competitor", reason
    # Uniswap V3: swap output below amountOutMinimum (profit too thin or price moved)
    if "TooLittleReceived" in raw or "0x39d35496" in raw or "Too little received" in raw:
        return "swap_unprofitable", reason
    # Contract profit check or structural failure
    if "FL:" in raw:
        return "contract_revert", reason
    # Aave IRS arithmetic underflow: Panic(0x11) — collateral pool has 0 liquidity (100% utilization).
    # WETH.balanceOf(aWETH)=0 → IRS computes 0 - collateralToSeize → underflow.
    # Not fixable by retrying — condition resolves when borrowers repay WETH.
    # Apply long cooldown (1800s) to stop gas burn; position stays in watchlist.
    if "Panic error 0x11" in raw or ("4e487b71" in raw and "0011" in raw):
        return "pool_no_liquidity", "Panic(0x11): collateral pool has zero liquidity"
    # RPC failure (rate limit, network error) — can't determine real reason.
    # H1 (2026-09-15): после _replay_across_endpoints сюда доходит только контрактный
    # ответ, так что ветка стала подстраховкой, а не основным путём. Оставлена
    # намеренно и дополнена `block not found`/`-32001` (отставшая реплика — именно тот
    # случай, что 15.09 прошёл мимо списка и стал generic "revert"): перечень способов
    # сломаться неполон всегда, поэтому он и не должен быть единственной защитой.
    if any(x in raw for x in ["429", "Too Many Requests", "Connection", "timeout",
                              "header not found", "block not found", "-32001"]):
        return "rpc_error", reason
    # Empty revert data ('0x'): our contract reverted without a message.
    # gas_used is 100k-900k here (extremes handled by pre-filters above).
    # Appears when Balancer callback revert propagation strips the error string.
    # Terminal (no retries): if positions were liquidatable a retry would
    # hit the same profit-check failure; if not liquidatable, retry always fails.
    if "'0x'" in reason or reason.strip() in ("('execution reverted', '0x')", "0x"):
        return "contract_revert", "empty_revert_data"
    return "revert", reason


def _detect_competitor(w3: Web3, borrower: str, our_block: int, path: str = "") -> dict | None:
    """Find the recent liquidation of `borrower` near our revert block.

    D1 (2026-08-14): раньше сканировался только Aave `LiquidationCall` — для
    Morpho-файра форензика была слепа (кто нас обогнал и на сколько блоков было
    неизвестно всегда). Для Morpho берём core-событие
    `Liquidate(bytes32 id, address caller, address borrower, ...)`: в топиках
    [1]=id, [2]=caller(=ликвидатор), [3]=borrower — адрес ликвидатора берётся из
    ТОПИКА, а не из data (в data лежат repaid/seized/badDebt).
    """
    try:
        borrower_topic = "0x" + borrower[2:].lower().zfill(64)
        if path == EXEC_PATH_PROTOCOL_MOONWELL:
            # MW-L3: LiquidateBorrow Compound v2 не индексирует заёмщика — фильтра по топику нет;
            # кто взял и в каком флешблоке — сверка после N* в workers/moonwell_shot.
            return None
        if path == EXEC_PATH_PROTOCOL_MORPHO:
            pool_addr = getattr(config, "MORPHO_BLUE_ADDRESS", "")
            topic0 = _MORPHO_LIQUIDATE_TOPIC
        else:
            pool_addr = getattr(config, "AAVE_POOL_ADDRESS", "")
            topic0 = _LIQUIDATION_CALL_TOPIC
        if not pool_addr:
            return None
        logs = w3.eth.get_logs({
            "fromBlock": max(0, our_block - 40),
            "toBlock": our_block,
            "address": Web3.to_checksum_address(pool_addr),
            "topics": [topic0, None, None, borrower_topic],
        })
        if not logs:
            return None
        liq_log = logs[-1]
        data = liq_log["data"]
        data_hex = data.hex() if isinstance(data, bytes) else (data[2:] if data.startswith("0x") else data)
        tx_hash = liq_log["transactionHash"]
        if isinstance(tx_hash, bytes):
            tx_hash = tx_hash.hex()
        liq_block = liq_log["blockNumber"]
        block_diff = our_block - liq_block
        if path == EXEC_PATH_PROTOCOL_MORPHO:
            caller_topic = liq_log["topics"][2]
            caller_hex = caller_topic.hex() if isinstance(caller_topic, (bytes, bytearray)) else str(caller_topic)
            liquidator = "0x" + caller_hex[-40:]
        else:
            liquidator = "0x" + data_hex[128:192][-40:]
        return {
            "liquidator": liquidator,
            "tx_hash": tx_hash,
            "block_diff": block_diff,
            "ahead_ms": block_diff * _base_time.step_at(time.time()) * 1000,
        }
    except Exception:
        return None


# ════════════════════════════════════════════════════════════════════════════
# COLD finalizers (HOT P1 #4) — run on _cold_pool, OFF the hot receipt thread.
# They only do forensic/notification work that does NOT gate the next fire:
#   competitor getLogs, db.insert_execution, db.update_execution_attempt_by_id,
#   TG, event_bus, rpc_state_cache.record_inclusion.
# All cooldown/nonce/blacklist/retry mutations already happened on the hot thread,
# so there are NO shared-dict mutations here → no locks needed. DB rows are keyed by
# attempt_id (forensics) or appended (executions), so out-of-order cold workers are safe.
# ════════════════════════════════════════════════════════════════════════════

def _cold_finalize_broadcast_fail(item: PendingTx) -> None:
    try:
        db.update_execution_attempt_by_id(item.attempt_id, {
            "status": "broadcast_fail",
            "loss_reason": f"broadcast_fail: {item.broadcast_error}"[:200]
                           if item.broadcast_error else "broadcast_fail",
        })
    except Exception:
        pass


def _cold_finalize_timeout(item: PendingTx, t_timeout: float) -> None:
    try:
        db.update_execution_attempt_by_id(item.attempt_id, {
            "status": "timeout",
            "receipt_at": t_timeout,
            "receipt_ms": (t_timeout - item.sent_at) * 1000,
            "loss_reason": "receipt_timeout",
        })
    except Exception:
        pass
    # H2-4: вторая половина дыры из §6 п.4 — отправленная транзакция, по которой
    # receipt'а так и не пришло, тоже не оставляла в `executions` ни строки.
    # `revert_category` намеренно НЕ ставим: исход неизвестен, транзакция могла и
    # пройти, а непустая категория в get_consecutive_reverts считается ревертом и
    # двигала бы kill switch по нашему незнанию. `success=0` без категории эта
    # функция трактует ровно как надо — «пропустить, streak не трогать».
    try:
        db.insert_execution({
            "borrower":            item.borrower,
            "tx_hash":             getattr(item, "tx_hash", None),
            "success":             False,
            "expected_profit_usd": item.expected_profit,
            "collateral_symbol":   item.collateral_symbol,
            "debt_symbol":         item.debt_symbol,
            "path":                item.path,
            "attempt_id":          item.attempt_id,
            "error":               "receipt_timeout",
            "elapsed_ms":          (t_timeout - item.sent_at) * 1000,
        })
    except Exception:
        pass


def _cold_finalize_success(item: PendingTx, tx_hash: str, borrower: str, gas_used: int,
                           gas_price_gwei, gas_cost_usd, block_num: int,
                           inclusion_ms, total_ms: float, t_receipt: float, _tg) -> None:
    # Notify backrun_worker and cascade_worker.
    # execution_worker publishes this for its own path; sniper_loop doesn't —
    # without this, backrun/cascade are blind to all sniper_loop liquidations.
    try:
        from core.event_bus import publish as _ev_pub
        from core.event_types import EXECUTION_SUCCESS as _ES
        _ev_pub({
            "type":              _ES,
            "borrower":          borrower,
            "collateral_symbol": item.collateral_symbol,
            "debt_symbol":       item.debt_symbol,
            "debt_to_cover_usd": item.debt_to_cover_usd,
            "liq_bonus":         item.liq_bonus,
            "expected_profit":   item.expected_profit,
            "tx_hash":           tx_hash,
        })
    except Exception:
        pass

    # DB log
    try:
        db.insert_execution({
            "borrower":            borrower,
            "tx_hash":             tx_hash,
            "success":             True,   # insert_execution reads data.get("success") → must be truthy
            "gas_used":            gas_used,
            "gas_price_gwei":      gas_price_gwei,
            "gas_cost_usd":        gas_cost_usd,
            "expected_profit_usd": item.expected_profit,
            "block_number":        block_num,
            "collateral_symbol":   item.collateral_symbol,
            "debt_symbol":         item.debt_symbol,
            "path":                item.path,
            "attempt_id":          item.attempt_id,
        })
    except Exception:
        pass

    # Forensics update — include inclusion_ms and winning_rpc
    try:
        db.update_execution_attempt_by_id(item.attempt_id, {
            "status": "success",
            "receipt_at": t_receipt,
            "receipt_ms": total_ms,
            "block_number": block_num,
            "gas_used": gas_used,
            "inclusion_ms": inclusion_ms,
            "winning_rpc": item.winning_url or None,
        })
    except Exception:
        pass

    # Audit09: feed real inclusion latency into rpc_state_cache for Smart Routing
    if inclusion_ms is not None and item.winning_url:
        try:
            from cache import rpc_state_cache as _rsc
            _rsc.record_inclusion(item.winning_url, inclusion_ms)
        except Exception:
            pass

    # TG notification
    if _tg:
        try:
            _tg.notify_liquidation_executed(
                borrower=borrower,
                profit_usd=item.expected_profit,
                gas_cost_usd=gas_cost_usd or 0.0,
                collateral_symbol=item.collateral_symbol,
                debt_symbol=item.debt_symbol,
                tx_hash=tx_hash,
                protocol=_tg.protocol_from_exec_path(getattr(item, "path", "")),
                path_label=_path_label(getattr(item, "trigger_reason", "")),
            )
        except Exception:
            pass


def _build_forensic_update(item: PendingTx, comp: dict | None) -> dict:
    return {
        "tx_send_ms": item.tx_send_ms,
        "oracle_price_at_send": item.oracle_price_at_send,
        "liq_price_at_send": item.liq_price_at_send,
        "oracle_gate_ratio": item.oracle_gate_ratio,
        "competitor_address": comp.get("liquidator") if comp else None,
        "competitor_tx_hash": comp.get("tx_hash") if comp else None,
        "competitor_block_diff": comp.get("block_diff") if comp else None,
        "competitor_ahead_ms": comp.get("ahead_ms") if comp else None,
    }


def _explain(category: str, reason: str, comp) -> str:
    try:
        from services.liq_attribution import explain_single
        return explain_single(category, reason, comp)
    except Exception:
        return ""


def _path_label(trigger: str) -> str:
    try:
        from services.liq_attribution import path_label
        return path_label(trigger)
    except Exception:
        return trigger or ""


def _maybe_detect_competitor(borrower: str, block_num: int, revert_category: str,
                             path: str = "") -> dict | None:
    """Cold-path competitor detection (getLogs) — only for not_liquidatable/competitor."""
    if revert_category not in ("not_liquidatable", "competitor"):
        return None
    comp = _detect_competitor(_get_cold_w3(), borrower, block_num, path)
    if comp and comp.get("tx_hash"):       # LTG (06.11): Atlas или вне Atlas, idx, tip — для пуша «Не взяли»
        try:
            from services import liq_attribution as _la
            comp["info"] = _la.tx_info(str(comp["tx_hash"])) or {}
            comp["gas_price_gwei"] = comp["info"].get("tip_gwei")
        except Exception:
            pass
    if comp:
        print(
            f"[SNIPER] competitor found {borrower[:10]}... "
            f"liquidator={comp['liquidator']} ahead={comp['ahead_ms']:.0f}ms "
            f"tx={comp['tx_hash'][:18]}..."
        )
    return comp


def _cold_finalize_revert_retry(item: PendingTx, tx_hash: str, borrower: str, gas_used: int,
                                gas_price_gwei, gas_cost_usd, block_num: int, inclusion_ms,
                                total_ms: float, t_receipt: float, revert_category: str,
                                revert_reason: str, retries_used: int, _tg) -> None:
    comp = _maybe_detect_competitor(borrower, block_num, revert_category,
                                    str(getattr(item, "path", "") or ""))
    forensic_update = _build_forensic_update(item, comp)

    # ── H2-4 (разбор 2026-09-15 §6 п.4): строка в `executions` на ПЕРВОМ реверте ──
    # До фикса `insert_execution` жил только в `_cold_finalize_revert_final`, т.е. после
    # исчерпания ретраев. Любой честно retryable-реверт, после которого ретрая не
    # случилось (позиция ушла, гейт скипнул, движок перезапустился), не оставлял в
    # таблице НИЧЕГО — и всё, что читает `executions`, на этот класс отказов слепло:
    # `get_consecutive_reverts` (kill switch) и `get_daily_loss_usd` (дневной лимит).
    # 15.09 это дало ровно то, что должно было: шесть файров, ноль строк, последняя
    # запись в таблице от 02.09 — kill switch не знал, что мы стреляли вообще.
    #
    # Двойного счёта нет: ретрай — это НОВАЯ транзакция со своим tx_hash и своим
    # receipt'ом, поэтому каждая реально отправленная tx даёт ровно одну строку —
    # здесь (если её будут перестреливать) либо в `_cold_finalize_revert_final`
    # (если это была последняя попытка).
    try:
        db.insert_execution({
            "borrower":            borrower,
            "tx_hash":             tx_hash,
            "success":             False,
            "gas_used":            gas_used,
            "gas_price_gwei":      gas_price_gwei,
            "gas_cost_usd":        gas_cost_usd,
            "expected_profit_usd": item.expected_profit,
            "block_number":        block_num,
            "collateral_symbol":   item.collateral_symbol,
            "debt_symbol":         item.debt_symbol,
            "path":                item.path,
            "attempt_id":          item.attempt_id,
            "revert_reason":       revert_reason,
            "revert_category":     revert_category,
            "elapsed_ms":          total_ms,
            # Ключи comp — доменные (`liquidator`/`block_diff`/`ahead_ms`), а колонки
            # `executions` — с префиксом competitor_. Перекладываем явно, как это
            # делает _build_forensic_update; `comp["tx_hash"]` — ЧУЖАЯ транзакция и
            # в одноимённую колонку попасть не должна.
            "competitor_address":        (comp or {}).get("liquidator"),
            "competitor_block_diff":     (comp or {}).get("block_diff"),
            "competitor_ahead_ms":       (comp or {}).get("ahead_ms"),
            "competitor_gas_price_gwei": (comp or {}).get("gas_price_gwei"),
        })
    except Exception:
        pass

    # TG: notify on first revert — per-borrower 30s rate limit.
    if _tg and retries_used == 0:
        try:
            _tg.notify_sniper_revert(
                borrower=borrower,
                collateral_symbol=item.collateral_symbol,
                debt_symbol=item.debt_symbol,
                profit_usd=item.expected_profit,
                cause=revert_category,
                n_reverts=1,
                gas_used=gas_used,
                trigger_reason=item.trigger_reason,
                exec_path=getattr(item, "path", ""),
                explain=_explain(revert_category, revert_reason, comp),
            )
        except Exception:
            pass

    try:
        db.update_execution_attempt_by_id(item.attempt_id, {
            "status": "revert_retry",
            "receipt_at": t_receipt,
            "receipt_ms": total_ms,
            "block_number": block_num,
            "gas_used": gas_used,
            "inclusion_ms": inclusion_ms,
            "winning_rpc": item.winning_url or None,
            "loss_reason": f"{revert_category}_retry_{retries_used + 1}: {revert_reason}"[:200],
        } | forensic_update)
    except Exception:
        pass


def _cold_finalize_revert_final(item: PendingTx, tx_hash: str, borrower: str, gas_used: int,
                                gas_price_gwei, gas_cost_usd, block_num: int, inclusion_ms,
                                total_ms: float, t_receipt: float, revert_category: str,
                                revert_reason: str, n_reverts: int, _tg) -> None:
    comp = _maybe_detect_competitor(borrower, block_num, revert_category,
                                    str(getattr(item, "path", "") or ""))
    forensic_update = _build_forensic_update(item, comp)

    # DB log
    try:
        db.insert_execution({
            "borrower":            borrower,
            "tx_hash":             tx_hash,
            "success":             False,
            "gas_used":            gas_used,
            "gas_price_gwei":      gas_price_gwei,
            "gas_cost_usd":        gas_cost_usd,
            "expected_profit_usd": item.expected_profit,
            "block_number":        block_num,
            "collateral_symbol":   item.collateral_symbol,
            "debt_symbol":         item.debt_symbol,
            "path":                item.path,
            "attempt_id":          item.attempt_id,
            "revert_reason":       revert_reason,
            "revert_category":     revert_category,
            "elapsed_ms":          total_ms,
        })
    except Exception:
        pass

    # Forensics update — include inclusion_ms for delivery analysis
    try:
        db.update_execution_attempt_by_id(item.attempt_id, {
            "status": "revert",
            "receipt_at": t_receipt,
            "receipt_ms": total_ms,
            "block_number": block_num,
            "gas_used": gas_used,
            "inclusion_ms": inclusion_ms,
            "winning_rpc": item.winning_url or None,
            "loss_reason": f"{revert_category}: {revert_reason}"[:200],
        } | forensic_update)
    except Exception:
        pass

    # TG: notify on final revert (all retries exhausted) — per-borrower 30s rate limit.
    if _tg:
        try:
            _tg.notify_sniper_revert(
                borrower=borrower,
                collateral_symbol=item.collateral_symbol,
                debt_symbol=item.debt_symbol,
                profit_usd=item.expected_profit,
                cause=f"{revert_category} ×{n_reverts}",
                n_reverts=n_reverts,
                gas_used=gas_used,
                trigger_reason=item.trigger_reason,
                exec_path=getattr(item, "path", ""),
                explain=_explain(revert_category, revert_reason, comp),
            )
        except Exception:
            pass


def receipt_collector_loop():
    """Main loop — runs as a daemon thread. Processes pending tx receipts.

    HOT P1 #4: this is the single HOT consumer. It does only fire-unblocking work
    inline and offloads forensics/notify to _cold_pool. Uses a short-timeout w3 (6s).
    """
    w3 = _get_receipt_w3(timeout=6)

    try:
        from tg import notifier as _tg
    except Exception:
        _tg = None

    global _last_cleanup

    print("[RECEIPT_COLLECTOR] started")

    while True:
        try:
            item = _pending.get(timeout=5)
        except queue.Empty:
            # Plan 11 ШАГ 1: periodic cleanup of expired cooldowns
            now = time.time()
            if now - _last_cleanup > _CLEANUP_INTERVAL:
                _cleanup_cooldowns()
                _last_cleanup = now
                # RC-B2: health probe — reconnect w3 if connection dead
                try:
                    w3.eth.chain_id
                except Exception:
                    try:
                        w3 = _get_receipt_w3(timeout=6, rotate=True)
                        print("[RECEIPT_COLLECTOR] w3 reconnected (idle probe)")
                    except Exception as _re:
                        print(f"[RECEIPT_COLLECTOR] w3 reconnect failed: {_re}")
            continue

        try:
            _process_receipt(w3, item, _tg)
            if _hot_receipt_w3[0] is not None:          # BR15b: узел сменён в _wait_receipt
                w3, _hot_receipt_w3[0] = _hot_receipt_w3[0], None
        except Exception as e:
            print(f"[RECEIPT_COLLECTOR] error: {e}")
            # Always clear execution state on any error
            clear_execution(item.borrower)
            # RC-B2: reconnect w3 on any unhandled exception (likely RPC failure).
            # rotate=True — переподключение к ТОМУ ЖЕ упавшему узлу ничего не чинит.
            try:
                w3 = _get_receipt_w3(timeout=6, rotate=True)
            except Exception:
                pass


def chain_pending_nonce(address: str, n_nodes: int = 2) -> int | None:
    """BR4 (H2): nonce `pending` с нескольких узлов receipt-цепочки — МАКСИМУМ ответивших.

    Отстающий узел недосчитывает (не видит только что включённые/принятые tx полосы), а
    завысить nonce узел не может. None — не ответил ни один."""
    from services.web3_factory import shared_w3
    best = None
    for url in _receipt_urls()[:max(1, n_nodes)]:
        try:
            n = int(shared_w3(url, timeout=2.0).eth.get_transaction_count(address, "pending"))
        except Exception:
            continue
        best = n if best is None else max(best, n)
    return best


def _safe_resync_operator(item: "PendingTx", label: str) -> None:
    """BR4 (H2, NONCE_SAFE_RESYNC): ресинк полосы после broadcast_fail/timeout.

    Было: `pending` с ОДНОГО узла и только вниз (`onchain < cur → reset`) — отстающий узел
    опускал счётчик под tx в полёте, а вверх полоса не шла никогда (F2: после ручной tx с KEY_1
    движок 02.10 дважды подписал израсходованный nonce 14). Стало: максимум по 2 узлам; nonce
    этой tx не израсходован (chain ≤ nonce) → release (последний слот — вниз, иначе в пул
    свободных); цепь впереди счётчика → вверх."""
    import cache.operator_pool as _op_pool
    addr = item.operator_address
    cur = _op_pool.get_nonce_for_address(addr)
    if cur is None:
        return
    chain = chain_pending_nonce(addr)
    if chain is None or chain <= item.nonce:
        _op_pool.release_nonce_by_address(addr, item.nonce)
    act = ""
    if chain is not None:
        act, _b, _f = _op_pool.sync_chain_by_address(addr, chain, idle_sec=float("inf"))
    now_n = _op_pool.get_nonce_for_address(addr)
    print(f"[RECEIPT_COLLECTOR] {label} op nonce safe-resync {addr[:10]}: tx_nonce={item.nonce} "
          f"chain={chain if chain is not None else '?'} local {cur}→{now_n}"
          f"{' ↑' if act == 'up' else ''}")
    try:                                   # SNC (09.11): счётчик цепи стоит, выстрелы не ложатся — пробка в пуле
        from services import lane_unstick as _unstick
        _unstick.note_miss(addr, int(item.nonce), chain)
    except Exception as e:  # noqa: BLE001
        print(f"[UNSTICK] hook error: {type(e).__name__}: {str(e)[:100]}")


def _resync_dropped_nonce(w3: Web3, item: PendingTx, label: str) -> None:
    """Resync nonce after a TX that was allocated but NOT consumed (broadcast_fail / drop).

    #12 (2026-05-30): routes to the operator pool BY ADDRESS for extra-EOA fires, else the
    shared hint. NEVER call on a confirmed revert (Arbitrum consumes the nonce there).
    Resync target is chain-pending count, which includes in-flight sibling txs, so the
    hint never regresses past genuinely-occupied nonces (symmetric for both pools).
    """
    if item.nonce < 0:
        return
    # #12: extra-operator fire → resync THAT operator's pool nonce (not the shared hint).
    if item.operator_address and bool(getattr(config, "NONCE_SAFE_RESYNC", False)):
        _safe_resync_operator(item, label)
        return
    if item.operator_address:
        try:
            import cache.operator_pool as _op_pool
            onchain = w3.eth.get_transaction_count(item.operator_address, "pending")
            cur = _op_pool.get_nonce_for_address(item.operator_address)
            if cur is not None and onchain < cur:
                _op_pool.reset_nonce_for_address(item.operator_address, onchain)
                print(f"[RECEIPT_COLLECTOR] {label} op nonce resync {item.operator_address[:10]}: chain={onchain} (was {cur})")
        except Exception:
            pass
        return
    # Primary (shared) pool — resync from chain-pending.
    try:
        from services.wallet import get_account as _ga
        onchain_nonce = w3.eth.get_transaction_count(_ga().address, "pending")
        current_hint = get_nonce_hint()
        if onchain_nonce < current_hint:
            reset_nonce(onchain_nonce)
            print(f"[RECEIPT_COLLECTOR] {label} nonce resync↓: chain={onchain_nonce} (was {current_hint})")
        elif onchain_nonce > current_hint:
            # BUG-NONCE-STALE (2026-06-08): if bootstrap used a stale RPC (lava.build),
            # hint can be far below the real nonce → all fires get "nonce too low".
            # Advance hint to chain-pending so next fire uses the correct nonce.
            advance_nonce_from_chain(onchain_nonce)
            print(f"[RECEIPT_COLLECTOR] {label} nonce resync↑: chain={onchain_nonce} (was {current_hint})")
    except Exception:
        # RPC unavailable — fall back to exact-slot return.
        current_hint = get_nonce_hint()
        if item.nonce < current_hint:
            reset_nonce(item.nonce)
            print(f"[RECEIPT_COLLECTOR] {label} nonce reset (fallback): {item.nonce} (was {current_hint})")


# ── B5b (2026-09-28): контракт v5 не ревертит на ранней посадке / проигранной гонке ──
# Предпроверка MorphoLiquidatorV5 эмитит MorphoSkipped(borrower, marketId, reason) и
# выходит УСПЕШНО (status=1, ~91–94k газа на форке 15.09). Без этой ветки такой файр
# записался бы как SUCCESS. Причина уже в логе — реплей через eth_call не нужен.
_MORPHO_SKIPPED_TOPIC = bytes(Web3.keccak(text="MorphoSkipped(address,bytes32,uint8)"))
_V5_SKIP_CATEGORY = {
    1: ("not_liquidatable", "MorphoSkipped(1): healthy — price not applied yet / recovered"),
    2: ("competitor", "MorphoSkipped(2): no debt — liquidated by someone else"),
    3: ("competitor", "MorphoSkipped(3): seized > remaining — partly taken by someone else"),
    4: ("revert", "MorphoSkipped(4): deadline passed"),
}


def reclassify_skip(skip: tuple[str, str] | None, borrower: str) -> tuple[str, str] | None:
    """RC (15.10): MorphoSkipped(1) «здорова» при чужой ликвидации этого заёмщика во флешблоке —
    проигранная гонка, не ошибка модели. 52641556: одна tx конкурента 0x8dfcb766 частично
    ликвидировала 5 заёмщиков сразу за transmit, остаток с HF≥1 → наши 5 tx как not_liquidatable
    (кулдаун заёмщика, тормоз 4/60 с → 5 мин)."""
    if skip is None or skip[0] != "not_liquidatable":
        return skip
    try:
        from services.flashblocks_feed import is_preconf_liquidated as _ipl
        if _ipl(borrower):
            return "competitor", skip[1] + " — чужая ликвидация во флешблоке"
    except Exception:
        pass
    return skip


def morpho_v5_skip(receipt) -> tuple[str, str] | None:
    """(категория, причина) если в квитанции есть MorphoSkipped нашего v5; иначе None."""
    v5 = str(getattr(config, "MORPHO_V5_CONTRACT_ADDRESS", "") or "").lower()
    if not v5:
        return None
    for lg in (receipt.get("logs") or []):
        try:
            topics = lg.get("topics") or []
            if (str(lg.get("address", "")).lower() != v5 or not topics
                    or bytes(topics[0]) != _MORPHO_SKIPPED_TOPIC):
                continue
            reason = int.from_bytes(bytes(lg.get("data") or b"")[-32:], "big")
            return _V5_SKIP_CATEGORY.get(reason, ("revert", f"MorphoSkipped({reason})"))
        except Exception:
            continue
    return None


# ── MW-L3 (13.10.2026): MoonwellLiquidatorV1 — та же схема, что v5 ──────────────────────
# Предпроверка эмитит MoonwellSkipped(borrower, mLoan, mColl, reason) и выходит успешно.
_MW_SKIPPED_TOPIC = bytes(Web3.keccak(text="MoonwellSkipped(address,address,address,uint8)"))
_MW_SKIP_CATEGORY = {
    1: ("not_liquidatable", "MoonwellSkipped(1): healthy — price not applied yet / recovered / taken"),
    2: ("competitor", "MoonwellSkipped(2): no debt — liquidated by someone else"),
    3: ("competitor", "MoonwellSkipped(3): no collateral left — taken by someone else"),
    4: ("revert", "MoonwellSkipped(4): deadline passed"),
    5: ("not_liquidatable", "MoonwellSkipped(5): collateral market has no cash"),
    6: ("not_liquidatable", "MoonwellSkipped(6): seize paused by guardian"),
    7: ("revert", "MoonwellSkipped(7): comptroller error code"),
    8: ("competitor", "MoonwellSkipped(8): paid unlock failed — taken / healthy at the new price (MW-PAID)"),
    9: ("competitor", "MoonwellSkipped(9): size clamped below our floor — cash/collateral/debt taken first (V4)"),
    10: ("competitor", "MoonwellSkipped(10): borrower's debt below our floor — taken first (V5)"),
}
# Ошибки контракта (селектор → категория). LiquidateFailed — не гонка: предпроверка в той же tx уже
# подтвердила shortfall и размер, отказ Comptroller = расхождение нашей модели → терминально.
_MW_ERRORS = {
    "88215f9c": ("swap_unprofitable", "ProfitTooLow"),
    "7f268b0c": ("contract_revert", "LiquidateFailed"),
    "eeddaac5": ("contract_revert", "RedeemFailed"),
    "7c214f04": ("contract_revert", "NotOperator"),
    "81ceff30": ("contract_revert", "SwapFailed"),
    "e86ee228": ("contract_revert", "BadHop"),
    "c4c321d1": ("contract_revert", "BadRoute"),          # MW-LITE
    "6c25f7f8": ("contract_revert", "BadCallback"),
    "48cbf26d": ("contract_revert", "TargetNotAllowed"),
    "3f409f9a": ("contract_revert", "TokenCallFailed"),
}


def moonwell_skip(receipt) -> tuple[str, str] | None:
    """(категория, причина), если в квитанции есть MoonwellSkipped нашего контракта; иначе None."""
    mw = str(getattr(config, "MOONWELL_CONTRACT_ADDRESS", "") or "").lower()
    if not mw:
        return None
    ours = {mw, str(getattr(config, "MOONWELL_LITE_ADDRESS", "") or "").lower()} - {""}   # MW-LITE: те же события
    for lg in (receipt.get("logs") or []):
        try:
            topics = lg.get("topics") or []
            if (str(lg.get("address", "")).lower() not in ours or not topics
                    or bytes(topics[0]) != _MW_SKIPPED_TOPIC):
                continue
            reason = int.from_bytes(bytes(lg.get("data") or b"")[-32:], "big")
            return _MW_SKIP_CATEGORY.get(reason, ("revert", f"MoonwellSkipped({reason})"))
        except Exception:
            continue
    return None


def moonwell_revert(raw: str) -> tuple[str, str] | None:
    """Ответ реплея → (категория, причина) по селектору ошибки MoonwellLiquidatorV1; иначе None."""
    low = (raw or "").lower()
    for sel, (cat, name) in _MW_ERRORS.items():
        if sel in low:
            if sel == "88215f9c":
                return _mw_profit_too_low(low)
            return cat, f"MoonwellLiquidatorV1.{name}"
    return None


def _mw_profit_too_low(low: str) -> tuple[str, str]:
    """ProfitTooLow(got, need). got < MOONWELL_PTL_RACE_FRAC × need — кэш залога выбрали до нас (контракт урезал
    redeem до остатка кэша: 13.11 got 0.067 из 0.563 USDC) — проигранная гонка, а не поломка свопа.
    Иначе — своп не окупил (проскальзывание/цена) — технический swap_unprofitable, как было."""
    m = re.search(r"88215f9c([0-9a-f]{64})([0-9a-f]{64})", low)
    if not m:
        return "swap_unprofitable", "MoonwellLiquidatorV1.ProfitTooLow"
    got, need = int(m.group(1), 16), int(m.group(2), 16)
    frac = float(getattr(config, "MOONWELL_PTL_RACE_FRAC", 0.5))
    if need > 0 and got < frac * need:
        return "competitor", f"MoonwellLiquidatorV1.ProfitTooLow got={got} need={need}: кэш залога выбран до нас"
    return "swap_unprofitable", f"MoonwellLiquidatorV1.ProfitTooLow got={got} need={need}"


# BR15b: текущий receipt-w3 горячего треда — _wait_receipt переключает узел, главный цикл подхватывает.
_hot_receipt_w3: list = [None]


def _wait_receipt(w3: Web3, tx_hash_bytes: bytes, tx_hash: str) -> tuple:
    """BR15b: квитанция в пределах RECEIPT_WAIT_SEC → (receipt, w3, которым её взяли).

    08.10 04:20: publicnode в каскаде отвечал 403 сразу, и любой отказ узла считался «tx не
    дошла»: все 4 живых выстрела записаны receipt_timeout (две были в блоке), узел не менялся —
    ротация была только на необработанном исключении и в простое. Теперь таймаутом считается
    только истёкший бюджет; отказ узла (4xx/5xx/обрыв) — следующий узел, бюджет тот же.
    RECEIPT_ROTATE_ON_ERROR=0 — как было: один вызов, любой отказ = таймаут."""
    from web3.exceptions import TimeExhausted
    budget = float(getattr(config, "RECEIPT_WAIT_SEC", 5.0))
    if not bool(getattr(config, "RECEIPT_ROTATE_ON_ERROR", False)):
        return w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=budget), w3
    deadline = time.time() + budget
    n_urls = max(1, len(_receipt_urls()))
    fails = 0
    while True:
        rem = deadline - time.time()
        if rem <= 0.05:
            raise TimeExhausted(f"receipt {tx_hash[:18]}: бюджет {budget:.1f}s исчерпан "
                                f"после {fails} отказов узлов")
        try:
            return w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=rem), w3
        except TimeExhausted:
            raise
        except Exception as e:
            fails += 1
            print(f"[RECEIPT_COLLECTOR] node error {tx_hash[:18]} ({str(e)[:80]}) → следующий узел")
            w3 = _get_receipt_w3(timeout=6, rotate=True)
            _hot_receipt_w3[0] = w3
            if fails % n_urls == 0:
                time.sleep(min(0.25, max(0.0, deadline - time.time())))   # круг отказов — пауза


def _wei(v) -> int:
    """Поле квитанции → int: web3 отдаёт часть полей OP-stack (l1Fee) hex-строкой."""
    if isinstance(v, str):
        return int(v, 16) if v.startswith(("0x", "0X")) else int(v or 0)
    return int(v or 0)


def _process_receipt(w3: Web3, item: PendingTx, _tg) -> None:
    """Wait for receipt and handle result — HOT phase only.

    HOT P1 #4: this runs on the single receipt thread. It performs ONLY the work that
    unblocks the next fire and keeps state correct (wait, clear_execution, nonce-resync,
    presigned invalidate, classify for cooldown tier, cooldown/blacklist mutations,
    in-memory stats). Forensic/notification work (competitor getLogs, DB, TG, event_bus,
    record_inclusion) is submitted to _cold_pool so the cascade is not serialized behind it.
    """
    borrower = item.borrower
    tx_hash = item.tx_hash

    if not tx_hash or tx_hash == "FAIL":
        # FIX-5: tx=FAIL = broadcast failed, nonce was allocated but tx never sent.
        # nonce_hint was already incremented by allocate_nonce() — return it to avoid
        # nonce gap that causes subsequent fires to get "nonce too low" errors.
        #
        # P2-#22 R1 (2026-05-29): resync from CHAIN-PENDING, not from the local item.nonce.
        # A blind reset to item.nonce regresses the shared hint past nonces that sibling fires
        # may have already sent (in-flight) in the same cascade → gap-refill re-treads an
        # in-flight nonce → "nonce too low"/"already known" silent drop. get_transaction_count
        # (pending) counts in-flight txs, so it never drops the hint below genuinely-occupied
        # nonces — symmetric with the timeout path below. Falls back to the old item.nonce
        # behaviour if the RPC is unavailable. See 2026-05-29_presign_nonce_staleness.md §3.
        _resync_dropped_nonce(w3, item, "FAIL")
        clear_execution(borrower)
        _finalize_batch_extras(item, "fail")   # FIX-1.3
        # Forensics: broadcast failed → COLD
        _cold_pool.submit(_cold_finalize_broadcast_fail, item)
        return

    # Wait for receipt — Arbitrum block = 0.25s; if not in chain after 5s it was rejected/dropped.
    receipt = None
    try:
        tx_hash_bytes = bytes.fromhex(tx_hash.replace("0x", ""))
        receipt, w3 = _wait_receipt(w3, tx_hash_bytes, tx_hash)
    except Exception as e:
        print(f"[RECEIPT_COLLECTOR] timeout/error {borrower[:10]}... tx={tx_hash[:18]}: {e}")
        # BUG-13 fix: add [SNIPER] tagged log for receipt timeout so it's visible in
        # [SNIPER] log searches. 287 such events during 2026-06-05 cascade were invisible
        # (only [RECEIPT_COLLECTOR] prefix), making FIRE count appear inflated vs REVERT+SUCCESS.
        print(
            f"[SNIPER] RECEIPT_TIMEOUT {borrower[:10]}... "
            f"{item.collateral_symbol}/{item.debt_symbol} "
            f"tx={tx_hash[:18]} elapsed={(time.time() - item.sent_at)*1000:.0f}ms"
        )
        clear_execution(borrower)
        _finalize_batch_extras(item, "timeout")   # FIX-1.3
        t_timeout = time.time()

        # TX never confirmed — nonce was allocated but not consumed. Resync from chain
        # so the slot is reusable and we don't leave a permanent nonce gap.
        # #12: routes to the operator pool by address for extra-EOA fires, else shared.
        _resync_dropped_nonce(w3, item, "timeout")

        # BUG-PRE-8 (2026-05-18): PRE_EVENT TX dropped (never in chain) → feed backoff.
        # After Fix-1 (skip Kairos for PRE_EVENT), direct paths can still be dropped by
        # sequencer in edge cases. Treat timeout of a PRE_EVENT TX as a bad-inclusion
        # event so per-borrower backoff activates after 2 consecutive drops.
        # In-memory backoff stays HOT (gates next fire); DB forensics → COLD.
        try:
            from cache.sniper_stats import pop_pre_event as _pop_pe
            _pe_asset = _pop_pe(tx_hash)
            if _pe_asset:
                print(f"[SNIPER] PRE_EVENT DROP {_pe_asset} tx={tx_hash[:18]}... (never in chain)")
                _pre_event_state.record_revert(borrower, -5000.0)
        except Exception:
            pass

        # Forensics: receipt timeout → COLD
        _cold_pool.submit(_cold_finalize_timeout, item, t_timeout)
        return

    status    = receipt.get("status", 0)
    gas_used  = receipt.get("gasUsed", 0)
    block_num = receipt.get("blockNumber", 0)
    t_receipt = time.time()
    total_ms  = (t_receipt - item.sent_at) * 1000

    # Compute gas cost in USD from receipt.effectiveGasPrice (actual gas price paid).
    # price_cache is in-memory → cheap, kept on the HOT thread (no RPC).
    # Readiness №4 (2026-08-14): OP-stack платит ДВЕ комиссии — L2 execution
    # (gasUsed × effectiveGasPrice) и L1 data fee (`l1Fee` в receipt'е, публикация
    # calldata на Ethereum). Учитывался только первый, поэтому gas_cost_usd занижал
    # реальный расход кошелька, а на нём стоят оба потолка (MAX_DAILY_LOSS_USD и новый
    # MAX_DAILY_RACE_LOSS_USD). На исследованной выборке Base l1Fee мал против L2, но
    # нулевым он не бывает и растёт с размером calldata / параметрами DA.
    l1_fee_wei = 0
    try:
        from cache.price_cache import get_price as _gp
        effective_gas_price = _wei(receipt.get("effectiveGasPrice", 0))  # wei
        gas_price_gwei = effective_gas_price / 1e9
        # RL (15.10): web3 отдаёт l1Fee hex-строкой ('0x38f01bedb') — int() падал, и весь
        # блок уходил в except: RACE_LOSS cost=n/a @0.0000gwei, потолок гонок был слеп.
        l1_fee_wei = _wei(receipt.get("l1Fee", 0))
        eth_price = _gp("WETH") or 0
        gas_cost_usd = ((gas_price_gwei * 1e-9 * gas_used + l1_fee_wei / 1e18) * eth_price
                        if eth_price else None)
    except Exception:
        gas_cost_usd = None
        gas_price_gwei = None
    # BD (15.10): расход своей tx сразу списываем с кэша баланса оператора. Кэш читается раз
    # в час; две свои tx (13:36, 13:53) съели 0.00023 ETH, кэш остался 0.0036 при реальных
    # 0.003365 — подрезка ставки посчитала от старого баланса и выстрел $509 умер в
    # `insufficient funds` на всех путях.
    try:
        if item.operator_address:
            import cache.operator_pool as _op_pool
            _op_pool.debit_balance_wei(item.operator_address,
                                       int(gas_used) * _wei(receipt.get("effectiveGasPrice", 0))
                                       + _wei(receipt.get("l1Fee", 0)))
            _op_pool.uncommit_spend(item.operator_address, item.nonce)   # LC (29.10): tx села
    except Exception:
        pass

    # Block inclusion latency: time from our tx send to sequencer including it.
    # block.timestamp is the sequencer's batch timestamp (seconds, Unix).
    # inclusion_ms ≈ sequencer processing delay; negative = server clock ahead of sequencer.
    # KEPT HOT: inclusion_ms feeds the not_liquidatable blacklist tier (incl<0=2/90s) below.
    inclusion_ms = None
    try:
        block = w3.eth.get_block(block_num)
        inclusion_ms = (block["timestamp"] - item.sent_at) * 1000
    except Exception:
        pass

    _inc_str = f" inclusion={inclusion_ms:.0f}ms" if inclusion_ms is not None else ""

    _v5_skip = (morpho_v5_skip(receipt) or moonwell_skip(receipt)) if status == 1 else None
    _v5_skip = reclassify_skip(_v5_skip, borrower)
    if _v5_skip is not None:
        # B5b: успешная tx, но ликвидации не было — дальше как проигрыш (RACE_LOSS,
        # re-arm при «ещё здорова», cooldown), категория — из события.
        status = 0
        print(f"[SNIPER] V5_SKIPPED {borrower[:10]}... "
              f"{item.collateral_symbol}/{item.debt_symbol} {_v5_skip[1]} "
              f"gas={gas_used} block={block_num}{_inc_str}")

    if status == 1:
        # ═══ SUCCESS ═════════════════════════════════════════════════════
        clear_execution(borrower)   # HOT: unblock claim immediately
        _finalize_batch_extras(item, "success")   # FIX-1.3: cooldown+requeue всех members
        _consecutive_reverts.pop(borrower, None)
        _retry_count.pop(borrower, None)
        # FIX-3 (2026-05-23, BUG-AUDIT-C): clear contract-revert state on success.
        try:
            from cache.execution_state import clear_contract_revert as _ccr
            _ccr(borrower)
        except Exception:
            pass
        _record_outcome(item.collateral_symbol, "success")  # Plan 11 ШАГ 6
        try:
            from cache.sniper_stats import record_outcome_reason as _ror
            _ror(item.trigger_reason, "success")
        except Exception:
            pass
        # BUG-PRE-6: if this was a pre-event fire — record outcome to per-asset PE stats.
        # In-memory backoff stays HOT (gates next fire).
        try:
            from cache.sniper_stats import pop_pre_event as _pop_pe, record_pre_event_outcome as _rpe
            _pe_asset = _pop_pe(tx_hash)
            if _pe_asset:
                _rpe(_pe_asset, True)
                print(f"[SNIPER] PRE_EVENT WIN {_pe_asset} tx={tx_hash[:18]}...")
                # BUG-83-C: reset per-borrower PRE_EVENT backoff state on success
                _pre_event_state.record_success(borrower)
        except Exception:
            pass

        # Nonce: on success, the nonce was consumed. get_nonce_hint() already
        # points past it (allocate_nonce incremented). No reset needed.

        _reason_str = f" trigger={item.trigger_reason} liq_age={item.liq_price_age_s:.0f}s" if item.trigger_reason != "standard" else ""
        print(
            f"[SNIPER] SUCCESS {borrower[:10]}... "
            f"{item.collateral_symbol}/{item.debt_symbol} "
            f"profit=${item.expected_profit:.2f} gas={gas_used} "
            f"block={block_num} total={total_ms:.0f}ms{_inc_str}{_reason_str}"
        )

        # COLD: event_bus + DB + record_inclusion + TG
        _cold_pool.submit(
            _cold_finalize_success, item, tx_hash, borrower, gas_used,
            gas_price_gwei, gas_cost_usd, block_num, inclusion_ms, total_ms, t_receipt, _tg,
        )
        return

    # ═══ REVERT ══════════════════════════════════════════════════════════
    n_reverts = _consecutive_reverts.get(borrower, 0) + 1
    _consecutive_reverts[borrower] = n_reverts

    # FIX-2: Invalidate presigned tx cache on revert.
    # Without this, the retry path re-sends the SAME raw bytes (same tx hash)
    # because presigned cache still holds the reverted nonce entry.
    # After invalidation, next sniper tick live-signs a fresh tx with updated params.
    try:
        from cache import presigned_tx_cache as _ptc
        _ptc.invalidate(borrower)
    except Exception:
        pass

    # IMPORTANT: a confirmed revert (receipt status=0, gas>0) means the TX was
    # included in a block — the nonce WAS consumed on Arbitrum (same as Ethereum).
    # Do NOT reset nonce_hint here: allocate_nonce() already incremented it past
    # this nonce when the TX was fired. The hint is already correct.

    # RC-B3: clear execution state before classify to unblock sniper_loop immediately.
    # clear_execution at retry/return path is idempotent.
    clear_execution(borrower)

    retries_used = _retry_count.get(borrower, 0)
    _record_outcome(item.collateral_symbol, "revert")  # Plan 11 ШАГ 6
    try:
        from cache.sniper_stats import record_outcome_reason as _ror
        _ror(item.trigger_reason, "revert")
    except Exception:
        pass
    # BUG-PRE-6/7: pre-event revert → triggers BUG-PRE-7 kill-switch when rate > 20%.
    # In-memory backoff + one-shot force_fetch stay HOT (gate / unblock next tick).
    try:
        from cache.sniper_stats import pop_pre_event as _pop_pe, record_pre_event_outcome as _rpe
        _pe_asset = _pop_pe(tx_hash)
        if _pe_asset:
            _rpe(_pe_asset, False)
            _inc_log = f" inclusion={inclusion_ms:.0f}ms" if inclusion_ms is not None else ""
            print(f"[SNIPER] PRE_EVENT REVERT {_pe_asset} tx={tx_hash[:18]}...{_inc_log}")
            # BUG-83-C (2026-05-16): per-borrower chain-loop backoff. When pre-event
            # TX lands before keeper TX (inclusion<-200ms), oracle on-chain is still
            # stale and Aave reverts. Trip after 2 consecutive bad inclusions.
            _pre_event_state.record_revert(borrower, inclusion_ms)
            # BUG-83-A (2026-05-16): close the post-revert blind window.
            # oracle_price_cache may still hold the pre-keeper-TX value (WS/HTTP
            # poll lag 7–12s); force a one-shot HTTP fetch so the next sniper
            # tick reads the fresh on-chain price instead of being gated.
            if inclusion_ms is not None and inclusion_ms < 0:
                try:
                    from workers.price_worker import force_fetch as _force_fetch
                    _force_fetch(_pe_asset)
                except Exception:
                    pass
    except Exception:
        pass

    # Classify — HOT: determines the cooldown tier below. Up to 2 RPC, but gated by
    # the gas pre-filter (M-1) so most cascade reverts skip the replay.
    # D1: путь передаётся внутрь — газовые эвристики и словарь revert-строк у
    # Aave и Morpho разные (см. _classify_revert).
    _item_path = str(getattr(item, "path", "") or "")
    if _v5_skip is not None:
        revert_category, revert_reason = _v5_skip
    else:
        revert_category, revert_reason = _classify_revert(w3, tx_hash, receipt, _item_path)

    # Readiness №4 (2026-08-14): ЦЕНА ПРОИГРАННОЙ ГОНКИ — мерить, а не угадывать.
    # На Arbitrum это было ≈$0.05 (потому FIX-2.5 и вывел race-loss из kill switch); под
    # C1 tip привязан к призу, и реверт, дошедший до MORPHO.liquidate (флеш уже взят),
    # платит по той же ставке. Числа отсюда — вход для калибровки MAX_DAILY_RACE_LOSS_USD
    # и GAS_TIP_PROFIT_PCT (в БД gas_cost_usd пишет уже _cold_finalize_revert).
    if revert_category in ("not_liquidatable", "competitor"):
        _cost = f"${gas_cost_usd:.2f}" if gas_cost_usd is not None else "n/a"
        print(f"[RACE_LOSS] {borrower[:10]}... {item.collateral_symbol}/{item.debt_symbol} "
              f"cost={_cost} gas={gas_used}@{(gas_price_gwei or 0):.4f}gwei "
              f"l1={l1_fee_wei / 1e18:.9f}ETH "
              f"path={_item_path or 'aave'} cat={revert_category}")

    # Non-Aave circuit-breaker feed (SafetyGateFloor / core.gates). INVARIANT #1: the Aave
    # finalize path never carries a "protocol_*" exec path, so this is a pure no-op for Aave
    # (and circuit_breaker.record_revert ignores protocol=="aave" anyway). Side-effect only.
    try:
        _cb_path = str(getattr(item, "path", "") or "")
        if _cb_path.startswith("protocol_"):
            from core.gates import circuit_breaker as _cbk
            _cbk.record_revert(_cb_path[len("protocol_"):], borrower,
                               revert_category, inclusion_ms=inclusion_ms)
    except Exception:
        pass

    # BUG-SWAP-OOG (2026-05-23): detect OOG in inner Uniswap pool call.
    # USDC/LUSD pool has extremely fragmented liquidity — traversing hundreds of ticks
    # for even a $997 swap exhausts ~450k gas, causing the outer TX to OOG near the
    # 1.2M gas limit. eth_call replay also OOGs → returns empty revert data ('0x').
    # Signal: generic "revert" category (no specific selector) + gas_used > 900k.
    # This is structurally unfixable via retry — needs a contract/path change.
    #
    # BUG-BATCH-OOG-MISCLASSIFY (2026-06-09): absolute threshold 900k was calibrated
    # for single TXs (OOG ~1.1M). Batch x5 reverts at position 3 naturally consume
    # 1.2-1.4M gas without being OOG → wrongly classified as swap_oog → 24h block.
    # Fix: ratio-based OOG: decode gas_limit from raw_tx, require gas_used >= 90% of limit.
    if revert_category == "revert" and gas_used >= 900_000:
        # FIX-BATCH-OOG-DEAD-DECODE (2026-06-12, форензика ночи 06-12): прежний
        # ratio-based фикс декодил raw_tx через eth_account.Account.decode_transaction —
        # этого метода НЕТ в eth_account 0.13.7 (всегда AttributeError → fallback 900k).
        # Итог: ВСЕ батч-ревёрты x3-x5 (gas 0.83-1.29M штатно, выше 900k но НИЖЕ
        # своего 90%-лимита) ложно классифицировались swap_oog → 24h блок (даже
        # фантомы с HF>1.0). Газ-лимит берём из РАЗМЕРА батча (данные уже в
        # item.batch_borrowers), зеркало _est_gas=100k+N*500k в _try_execute_batch_aio.
        _batch_n = len(getattr(item, "batch_borrowers", []) or []) + 1
        _oog_threshold = _oog_threshold_for_batch(_batch_n, _item_path)
        if gas_used >= _oog_threshold:
            revert_category = "swap_oog"
            print(
                f"[RECEIPT_CLASSIFIER] SWAP_OOG detected {borrower[:10]}... "
                f"{item.collateral_symbol}/{item.debt_symbol} gas={gas_used} "
                f"reason={str(revert_reason)[:60]} → 24h block"
            )

    # Skip retry for terminal failures: position gone (not_liquidatable) or swap structurally unprofitable.
    # pool_no_liquidity: skip retry — condition (no WETH in pool) won't resolve in seconds.
    # swap_oog: inner pool OOG — structurally unfixable by retry, needs contract/path change.
    # rpc_error / revert: retry — may succeed with fresh data on next tick.
    _terminal = revert_category in ("not_liquidatable", "swap_unprofitable", "contract_revert", "pool_no_liquidity", "swap_oog")

    # ── Fast retry (Plan 10 ШАГ 5 + Plan 11 ШАГ 2) ──────────────────
    # Up to _MAX_RETRIES (2) retries before exponential cooldown.
    if retries_used < _MAX_RETRIES and not _terminal:
        # FIX-1.3: retry перестреливает только primary (single-fire) — extras
        # освобождаем сейчас, иначе их claims висят до evict_stale_claims (90s).
        _finalize_batch_extras(item, "revert")
        _retry_count[borrower] = retries_used + 1
        print(
            f"[SNIPER] REVERT→RETRY({retries_used + 1}/{_MAX_RETRIES}) {borrower[:10]}... "
            f"{item.collateral_symbol}/{item.debt_symbol} "
            f"gas={gas_used} block={block_num} cause={revert_category} (will retry next tick)"
        )
        clear_execution(borrower)
        # COLD: competitor getLogs + TG first-revert + DB forensics
        _cold_pool.submit(
            _cold_finalize_revert_retry, item, tx_hash, borrower, gas_used,
            gas_price_gwei, gas_cost_usd, block_num, inclusion_ms, total_ms, t_receipt,
            revert_category, revert_reason, retries_used, _tg,
        )
        return

    # All retries exhausted → cooldown based on revert category (HOT: all mutations).
    # FIX-4: not_liquidatable = technical error (oracle lag / stale cache), NOT
    # market competition. Escalating cooldown here blocks the position during the
    # REAL price drop that follows. Fix: reset counter + 5s cooldown + HOT refresh.
    # competitor_won / unknown: exponential backoff is correct (competitor is fast).
    #
    # FIX-BOUNCE: distinguish oracle-lag from price oscillation using oracle_gate_ratio.
    # If ratio > 0.995 (price within 0.5% of liq_price), the position is in the
    # "bouncing zone" — ETH oscillates ±0.5% around threshold, causing endless 3-revert
    # cycles every ~15s. Apply 300s cooldown to stop gas burn.
    # If ratio < 0.995 (clearly liquidatable, >0.5% margin), FIX-4 applies: 5s + HOT refresh.
    # ── FIX-1.4 (2026-06-10): batch revert — вина НЕ атрибутируется primary ──
    # liquidateManyBalancer ревертит целиком из-за ЛЮБОГО из N членов. До фикса
    # primary получал not_liq counter/NOT_LIQ_BLOCK (5min/6h) или contract_revert
    # block (30min), реальный виновник оставался чистым → следующий тик собирал
    # batch с новым primary → серийный бан хороших позиций. Теперь: 15s cooldown
    # всем членам + HOT requeue (свежий breakdown), без blacklist; 3 batch-реверта
    # пары за 10 мин → пауза batch для пары (single-fire продолжает работать).
    # pool_no_liquidity исключён: asset-level блок корректен независимо от того,
    # кто из членов упёрся в пустой резерв (collateral у всех общий).
    if item.batch_borrowers and revert_category != "pool_no_liquidity":
        _finalize_batch_extras(item, "revert")
        cooldown_sec = 15.0
        _cooldowns[borrower] = time.time() + cooldown_sec
        _consecutive_reverts.pop(borrower, None)
        _retry_count.pop(borrower, None)
        try:
            from queues.positions_queue import add_addresses as _qadd_br, PRIORITY_HOT as _PHOT_BR
            _qadd_br([borrower], priority=_PHOT_BR)
        except Exception:
            pass
        _rearmed = _batch_still_liq_rearm(w3, item, borrower, revert_category)
        _pair_tripped = record_batch_pair_revert(item.collateral_symbol, item.debt_symbol)
        print(
            f"[SNIPER] BATCH_REVERT x{1 + len(item.batch_borrowers)} "
            f"{item.collateral_symbol}/{item.debt_symbol} cause={revert_category} "
            f"gas={gas_used} block={block_num}{_inc_str} → 15s cooldown all members, "
            f"no blacklist"
            f"{' | STILL_LIQ re-arm 2s: ' + ','.join(a[:10] + '...' for a in _rearmed) if _rearmed else ''}"
            f"{' | pair batch-blocked 10min' if _pair_tripped else ''}"
        )
        _cold_pool.submit(
            _cold_finalize_revert_final, item, tx_hash, borrower, gas_used,
            gas_price_gwei, gas_cost_usd, block_num, inclusion_ms, total_ms, t_receipt,
            revert_category, revert_reason, n_reverts, _tg,
        )
        return

    if revert_category == "not_liquidatable":
        # ── FIX-2.3 (2026-06-10, аудит пролива): re-verify вместо слепого бана ──
        # Кейс 0xD9CA02f2: 2 ранних реверта → NOT_LIQ_BLOCK → через 32s позиция
        # реально открылась → конкурент взял $10.4k через 17 блоков без борьбы.
        # not_liquidatable почти всегда = «выстрелили ДО oracle» (86% inclusion<0),
        # а НЕ «позиция исчезла». Перед баном проверяем on-chain HF: если СЕЙЧАС
        # HF<1 — позиция ликвидируема, бан вреден → немедленный re-arm (короткий
        # cooldown + HOT requeue + sniper_target + seed onchain_hf для sweeper-пути
        # FIX-2.1, который стреляет в обход oracle-гейтов).
        _hf_now = _reverify_onchain_hf(w3, borrower, _item_path)
        if _hf_now is not None and 0.0 < _hf_now < 1.0 and _still_liq_rearm_allowed(borrower):
            cooldown_sec = 2.0
            _cooldowns[borrower] = time.time() + cooldown_sec
            _consecutive_reverts.pop(borrower, None)
            _retry_count.pop(borrower, None)
            print(
                f"[SNIPER] REVERT_STILL_LIQ {borrower[:10]}... "
                f"{item.collateral_symbol}/{item.debt_symbol} on-chain HF={_hf_now:.4f} "
                f"inclusion={inclusion_ms} → re-arm (no NOT_LIQ_BLOCK), cooldown=2s"
            )
            # Seed подтверждённого HF в Position → _sweeper_confirmed() откроет
            # bypass-путь; sub1_since начинает отсчёт «≥2 блока» с этого момента.
            # D1: у Morpho своя изоляция (Invariant #3) — позиция лежит в
            # morpho_watchlist, а не в общем watchlist_cache; positions_queue и
            # sniper_targets тоже читаются только Aave-путём. Поэтому Morpho
            # взводим через СВОЙ приоритетный слот рефреша, иначе re-arm выше был
            # бы просто 2-секундным cooldown'ом без единого следствия.
            if _item_path == EXEC_PATH_PROTOCOL_MORPHO:
                try:
                    from cache.morpho_watchlist import get_borrower_position as _gbp_rv
                    from cache.position_cache import record_onchain_hf as _roh_rv
                    _pos_rv = _gbp_rv(item.collateral_symbol, borrower)
                    if _pos_rv is not None:
                        _roh_rv(_pos_rv, _hf_now)
                except Exception:
                    pass
                try:
                    from workers.morpho_scan_worker import enqueue_priority_admit as _mpa_rv
                    _mpa_rv([borrower])
                except Exception:
                    pass
            else:
                try:
                    from cache.watchlist_cache import get_positions as _gp_rv
                    from cache.position_cache import record_onchain_hf as _roh_rv
                    _pos_rv = _gp_rv(item.collateral_symbol).get(borrower)
                    if _pos_rv is not None:
                        _roh_rv(_pos_rv, _hf_now)
                except Exception:
                    pass
                try:
                    from queues.positions_queue import add_addresses as _qadd_rv, PRIORITY_HOT as _PHOT_RV
                    _qadd_rv([borrower], priority=_PHOT_RV)
                except Exception:
                    pass
                try:
                    from cache.sniper_targets import add_target as _st_rv
                    _st_rv(borrower, ttl=30)
                except Exception:
                    pass
            _cold_pool.submit(
                _cold_finalize_revert_final, item, tx_hash, borrower, gas_used,
                gas_price_gwei, gas_cost_usd, block_num, inclusion_ms, total_ms, t_receipt,
                revert_category, revert_reason, n_reverts, _tg,
            )
            return

        # FIX-PROLIV-DIAG-3 (2026-05-23): track consecutive not_liquidatable reverts.
        # Сюда попадаем только если re-verify подтвердил HF>=1 (или RPC недоступен).
        try:
            from cache.execution_state import record_not_liquidatable_revert as _rnlr
            _tripped_nl = _rnlr(borrower, inclusion_ms)
            if _tripped_nl:
                print(
                    f"[SNIPER] NOT_LIQ_BLOCK {borrower[:10]}... "
                    f"{getattr(item, 'collateral_symbol', '?')}/{getattr(item, 'debt_symbol', '?')} "
                    f"reason=not_liquidatable_chain_or_zombie inclusion={inclusion_ms} → block applied "
                    f"(incl<0=2/90s=60s OR short=4/60s=5min OR long=3/24h=6h)"
                )
        except Exception:
            pass
        _oracle_ratio = getattr(item, "oracle_gate_ratio", None)
        _is_near_miss = _oracle_ratio is not None and _oracle_ratio > 0.995
        _is_corr_lag  = getattr(item, "trigger_reason", "") in ("oracle_lag", "cache_drift")
        if _is_near_miss or _is_corr_lag:
            # Price oscillating around liq_price, OR oracle_lag/cache_drift trigger.
            # v2.17: oracle_lag/cache_drift always gets 30s (was 10s) to allow breakdown to
            # refresh corr_ratio_liq before retry. With 10s, breakdown didn't complete →
            # refile with stale corr_ratio_liq → on-chain HF=1.0006 → revert (2026-06-02).
            # Also applies when oracle_ratio ≤ 0.995 (corr-pair where ratio may not be near_miss
            # by USD proxy but trigger_reason signals oracle timing issue).
            cooldown_sec = 30.0 if _is_corr_lag else 10.0
            _cooldowns[borrower] = time.time() + cooldown_sec
            _retry_count.pop(borrower, None)   # RC-B1: reset so next fire gets full retries
            try:
                from queues.positions_queue import add_addresses as _qadd, PRIORITY_HOT as _PHOT
                _qadd([borrower], priority=_PHOT)
            except Exception:
                pass
        else:
            # Oracle lag or clear price drop → short retry (FIX-4)
            _consecutive_reverts.pop(borrower, None)
            cooldown_sec = 5.0
            _cooldowns[borrower] = time.time() + cooldown_sec
            _retry_count.pop(borrower, None)   # RC-B1: reset so next fire gets full retries
            try:
                from queues.positions_queue import add_addresses as _qadd, PRIORITY_HOT as _PHOT
                _qadd([borrower], priority=_PHOT)
            except Exception:
                pass
            # BUG-10 fix: re-arm sniper_targets (path 3D) for immediate retry after cooldown.
            try:
                from cache.sniper_targets import add_target as _st_rearm
                _st_rearm(borrower, ttl=30)
            except Exception:
                pass
    elif revert_category == "pool_no_liquidity":
        # Collateral pool is empty (100% utilization) — Panic(0x11) in Aave IRS.
        # GATE 0 #4 (audit 2026-05-30): the 6h block belongs at ASSET level (set below via
        # set_asset_pool_exhausted, which util_monitor lifts early when the reserve refills).
        # A 6h BORROWER-level cooldown would keep skipping THIS borrower for up to 6h AFTER
        # liquidity returns and the asset block is already lifted → missed liquidation on
        # recovery. Keep only a short belt-and-suspenders throttle here.
        cooldown_sec = 120.0
        _cooldowns[borrower] = time.time() + cooldown_sec
        _consecutive_reverts.pop(borrower, None)
        _retry_count.pop(borrower, None)   # RC-B1: reset so retry count doesn't persist across cooldown
        # Asset-level block: skip ALL liquidations with this collateral for 6h.
        coll_sym = item.collateral_symbol
        if coll_sym:
            # WARM P1 #14: route through set_asset_pool_exhausted (sets pool_exhausted
            # + reactive_set_at + persist, all under _asset_state_lock).
            _was_already_blocked = get_asset_pool_exhausted().get(coll_sym, 0) > time.time()
            # 2026-05-04: reactive=True so util_monitor honors min hold time.
            # FIX-2026-05-14-P3: set_asset_pool_exhausted persists for restart survival.
            set_asset_pool_exhausted(
                coll_sym, time.time() + _POOL_EXHAUSTED_COOLDOWN, reactive=True
            )
            if not _was_already_blocked:
                print(
                    f"[SNIPER] POOL_EXHAUSTED {coll_sym} reserve at 100% utilization — "
                    f"blocking all {coll_sym}-collateral liquidations for 6h"
                )
                if _tg:
                    try:
                        _tg.send_direct(
                            f"⛽ <b>Aave reserve exhausted: {coll_sym}</b>\n"
                            f"Panic(0x11) — {coll_sym} pool at 100% utilization.\n"
                            f"All {coll_sym}-collateral liquidations blocked 6h.\n"
                            f"Borrower: <code>{borrower[:10]}...</code>"
                        )
                    except Exception:
                        pass
    elif revert_category == "swap_oog":
        # Inner Uniswap pool exhausted gas (fragmented tick liquidity, e.g. USDC/LUSD).
        # Structurally unfixable — block borrower for 24h immediately (no 3-strike).
        from cache.execution_state import _OOG_BLOCK_SEC as _oog_sec, block_borrower_immediately as _bbi
        cooldown_sec = _oog_sec
        _cooldowns[borrower] = time.time() + cooldown_sec
        _consecutive_reverts.pop(borrower, None)
        _retry_count.pop(borrower, None)
        try:
            _bbi(borrower, _oog_sec)
            print(
                f"[SNIPER] SWAP_OOG_BLOCK {borrower[:10]}... "
                f"{item.collateral_symbol}/{item.debt_symbol} "
                f"gas={gas_used} → 24h block"
            )
            if _tg:
                try:
                    _tg.send_direct(
                        f"⛽ <b>SWAP_OOG: {item.collateral_symbol}/{item.debt_symbol}</b>\n"
                        f"Borrower <code>{borrower[:10]}...</code> gas={gas_used:,}\n"
                        f"Inner pool OOG (fragmented ticks) — 24h block.\n"
                        f"Needs contract/path fix."
                    )
                except Exception:
                    pass
        except Exception:
            pass
    else:
        cooldown_sec = min(_COOLDOWN_BASE_SEC * (2 ** (n_reverts - 1)), _COOLDOWN_MAX_SEC)
        _cooldowns[borrower] = time.time() + cooldown_sec
        _retry_count.pop(borrower, None)   # RC-B1: reset so retry count doesn't persist across cooldown

        # FIX-3 (2026-05-23, BUG-AUDIT-C): record contract-level revert.
        # After 3 consecutive reverts → 30 min block. Stops 0xc376147C MustNotLeaveDust loop.
        try:
            from cache.execution_state import record_contract_revert as _rcr
            _tripped = _rcr(borrower, revert_reason or revert_category or "")
            if _tripped:
                print(
                    f"[SNIPER] CONTRACT_REVERT_BLOCK {borrower[:10]}... "
                    f"reason={revert_category}/{(revert_reason or '')[:40]} → 30min block"
                )
        except Exception:
            pass

    _reason_str = f" trigger={item.trigger_reason} liq_age={item.liq_price_age_s:.0f}s" if item.trigger_reason != "standard" else ""
    print(
        f"[SNIPER] REVERT {borrower[:10]}... "
        f"{item.collateral_symbol}/{item.debt_symbol} "
        f"gas={gas_used} reverts={n_reverts} cause={revert_category} cooldown={cooldown_sec:.0f}s "
        f"block={block_num}{_inc_str}{_reason_str}"
    )

    # COLD: competitor getLogs + DB insert + DB forensics + TG (all retries exhausted)
    _cold_pool.submit(
        _cold_finalize_revert_final, item, tx_hash, borrower, gas_used,
        gas_price_gwei, gas_cost_usd, block_num, inclusion_ms, total_ms, t_receipt,
        revert_category, revert_reason, n_reverts, _tg,
    )
