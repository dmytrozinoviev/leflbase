"""
sniper_gates — gate chain and execution decision logic.

Owns:
  - All module-level gate state (borderline caches, stale dicts, skip counters)
  - _is_pre_event_disabled (pre-event kill switch — here to avoid circular import)
  - Gate helper functions: _log_gs, _skip, _drain_skip_log, _gate_skip_drain_loop
  - Borderline HF helpers: _fetch_borderline_hf, _submit_borderline_check_aio, etc.
  - _corr_ratio_hf, _compute_debt_oracle_margin
  - _candidate_score
  - _try_execute_aio — full 16-gate chain (async hot path)
  - sweep_gate_state_caches(now) — GC helper for sniper_loop.py

Dependency order: sniper_state → sniper_broadcast → sniper_gates
"""

import time
import threading
import queue as _queue_mod
import contextvars
import contextlib

import config
import core.kill_switch as _ks
from core.kill_switch import KILL_EVENT
from core.execution_paths import (
    EXEC_PATH_SNIPER_LOOP,
    EXEC_PATH_A_PRE_EVENT,
    EXEC_PATH_W_APPLY_WINDOW,
    EXEC_PATH_B_ORACLE_CONFIRMED,
    EXEC_PATH_S_SWEEPER,
)

from config import (
    HF_EXECUTION_THRESHOLD,
    CORR_BORDERLINE_RATIO_MIN,
    DEBT_ORACLE_GATE_MARGIN,
    DEBT_ORACLE_GATE_MARGIN_TIERS,
    MIN_PROFIT_USD,
    MIN_DEBT_USD,
    SKIP_DEBT_USD,
    MAX_DEBT_USD,
    CLOSE_FACTOR,
    CONTRACT_ADDRESS,
    GAS_LIMIT_LIQUIDATION,
    CHAIN_ID,
    GAS_MULTIPLIER_ATTACK,
)

from cache.price_cache import (
    get_price,
    get_oracle_price,
    is_oracle_pending,
    is_oracle_pending_fallback,
    get_oracle_update_age_ms,
    get_ws_lead_ms,
    get_oracle_pending_price,
    get_last_http_confirmed_oracle_price,
    set_applied_oracle_price,
    get_applied_oracle_price,
    applied_scheduler_alive,
    is_applied_uncertain,
    get_apply_window,
)
from cache import pre_event_state as _pre_event_state
from cache.execution_state import (
    is_executing,
    allocate_nonce,
    try_claim,
    is_contract_revert_blocked,
    is_incl_blocked,
    try_deep_override,
)
from cache import presigned_tx_cache as _presign_cache
from cache import availability_cache as _availability_cache
from cache.position_cache import safe_age
from cache.sniper_targets import add_target as _add_sniper_target
from cache import log_throttle as _log_throttle
from cache.sniper_stats import record_fire as _record_fire

from services.receipt_collector import get_cooldowns as _get_cooldowns, get_asset_pool_exhausted as _get_asset_pool_exhausted

from analysis.debt_side_utils import is_correlated_debt_pair
# FIX-4.4 (C10): граница 50/100% close factor — для _gate67_onchain_hf.
from analysis.aave_close_factor import CLOSE_FACTOR_HF_THRESHOLD as _CLOSE_FACTOR_HF_THRESHOLD
from workers.price_worker import get_onchain_ratio as _get_onchain_ratio

from workers.sniper_state import PRICE_DRIFT_MAX, LIQ_PRICE_MAX_AGE_SEC, PRE_COMPUTE_TTL
from workers.sniper_broadcast import _fire_async_coro

import cache.operator_pool as _op_pool

try:
    from cache.gas_cache import get_gas_price
except ImportError:
    def get_gas_price() -> float:
        return 0.020  # Arbitrum min gas in gwei

try:
    from tg import notifier as _tg_notifier
except Exception:
    _tg_notifier = None


# ── Pre-event per-asset kill switch ──────────────────────────────────────────
# BUG-PRE-7 (2026-05-14): per-asset auto-disable for pre-event fast-fire path.
# If revert_rate on pre-event fires exceeds threshold → temporarily block that asset.
_PRE_EVENT_DISABLED_UNTIL: dict[str, float] = {}
_PRE_EVENT_DISABLED_LOCK = threading.Lock()
_PRE_EVENT_REVERT_THRESHOLD = 0.20    # >20% revert rate → disable
_PRE_EVENT_MIN_FIRES_FOR_KS = 5       # need at least N fires to trust the rate
_PRE_EVENT_DISABLE_SEC = 600.0        # disable for 10 minutes after trip


def _is_pre_event_disabled(asset: str) -> bool:
    """Return True if pre-event path is temporarily disabled for `asset`."""
    now = time.time()
    with _PRE_EVENT_DISABLED_LOCK:
        until = _PRE_EVENT_DISABLED_UNTIL.get(asset, 0.0)
        if until > now:
            return True
    try:
        from cache import sniper_stats as _ss_ks
        rate = _ss_ks.get_pre_event_revert_rate(asset, min_fires=_PRE_EVENT_MIN_FIRES_FOR_KS)
    except Exception:
        rate = None
    if rate is not None and rate > _PRE_EVENT_REVERT_THRESHOLD:
        with _PRE_EVENT_DISABLED_LOCK:
            _PRE_EVENT_DISABLED_UNTIL[asset] = now + _PRE_EVENT_DISABLE_SEC
        print(
            f"[SNIPER] ⚠️  PRE_EVENT_KILL_SWITCH {asset}: revert_rate={rate:.0%} "
            f">{_PRE_EVENT_REVERT_THRESHOLD:.0%} — disabled for {_PRE_EVENT_DISABLE_SEC:.0f}s"
        )
        try:
            # FIX-2.4: send_admin не существует в tg.notifier — алерт молча падал.
            if _tg_notifier:
                _tg_notifier.send_direct(
                    f"⚠️ PRE_EVENT_KILL_SWITCH {asset}: revert_rate={rate:.0%} > "
                    f"{_PRE_EVENT_REVERT_THRESHOLD:.0%} — disabled for {_PRE_EVENT_DISABLE_SEC:.0f}s"
                )
        except Exception:
            pass
        return True
    return False


def _compute_debt_oracle_margin(asset: str) -> tuple[float, str]:
    """Return (margin, reason) for the debt-side oracle gate."""
    try:
        lead_ms = get_ws_lead_ms(asset)
    except Exception:
        lead_ms = None
    if lead_ms is None:
        return DEBT_ORACLE_GATE_MARGIN, "base(no_lead)"
    for upper_ms, margin in DEBT_ORACLE_GATE_MARGIN_TIERS:
        if lead_ms <= upper_ms:
            return margin, f"lead={lead_ms:.0f}ms"
    return DEBT_ORACLE_GATE_MARGIN_TIERS[-1][1], f"lead={lead_ms:.0f}ms"


# Borderline on-chain HF cache — for positions blocked by oracle gate with ratio ∈ [0.9997, 1.005].
_borderline_hf_cache: dict[str, tuple[float, float]] = {}  # borrower → (hf, timestamp)
_borderline_hf_lock  = threading.Lock()
_BORDERLINE_HF_TTL       = 5.0   # seconds
_borderline_inflight: set[str] = set()
# P2 #3: separate cache for Gate 11 corr-pair borderline verify.
_corr_borderline_hf_cache: dict[str, tuple[float, float]] = {}
_corr_borderline_inflight: set[str] = set()
_BORDERLINE_RATIO_MAX    = 1.005  # only query if oracle/liq_price within 0.5%
_BORDERLINE_MIN_PROFIT   = 5.0   # USD — skip check for dust positions

# LST collateral symbols — skip borderline on-chain verify (2026-05-28: opportunity cost
# of $33–44k missed positions >> revert cost of <$0.005).
_LST_CORR_SYMBOLS: frozenset[str] = frozenset({"weETH", "wstETH", "rETH"})

# FIX-82-1: Alchemy WS emits AnswerUpdated up to 2s before keeper TX lands in a block.
_ORACLE_FRESH_MS = 500   # ms; covers Alchemy→sequencer propagation lag

# Keccak4 of "getUserAccountData(address)" for eth_call encoding
_GAAD_SELECTOR = "bf92857c"

# ── Stale state tracking ──────────────────────────────────────────────────────
# BUG-83-D (2026-05-16): per-borrower throttle for URGENT HOT re-queue on SKIP_STALE.
_stale_requeue_last: dict[str, float] = {}

# BAL gate (fire-time re-check) requeue throttle — 30s to prevent queue spam
# when Balancer is drained during cascade (balancer_depth_insufficient skips).
_bal_requeue_last: dict[str, float] = {}
_BAL_REQUEUE_THROTTLE_SEC = 30.0

# GATE8 fix: corr pair anchor (WETH/WBTC) drift threshold for precompute requeue.
# Doesn't block fire — Gate 11 handles ratio. Triggers fresh precompute so dtc_wei/mp_wei
# are recomputed before next fire attempt (avoids mp_wei revert when anchor rises).
_CORR_ANCHOR_DRIFT_REQUEUE = 0.05   # 5%

# FIX-PROLIV-3 (2026-05-22): per-borrower STALE_BLOCK first-seen timestamp.
_stale_first_seen: dict[str, float] = {}
_STALE_EMERGENCY_SEC = 300.0   # 5 minutes → emergency refresh + TG alert
_stale_emergency_fired: dict[str, float] = {}  # borrower → last fire ts
_STALE_EMERGENCY_INTERVAL = 120.0  # re-fire emergency refresh at most every 2 min

# ── Skip-reason counters ──────────────────────────────────────────────────────
_skip_counts: dict[str, int] = {}
# BUG-79-D: log debt_liq_price=0 once per borrower per session to avoid hot-path spam.
_debt_no_liq_warned: set[str] = set()

# ── Gate skip analytics ────────────────────────────────────────────────────────
_gate_skip_queue: _queue_mod.Queue = _queue_mod.Queue(maxsize=500)
_gate_skip_throttle: dict[str, float] = {}
_GATE_LOG_HF_MAX = 1.008        # only log truly near-liq positions
_GATE_LOG_THROTTLE_SEC = 8.0    # max one DB row per borrower per gate per 8s

# Контекст текущего gate-чейна для логирования ВСЕХ гейтов (не только GATE0).
# Ставится в начале _try_execute_aio, читается из _skip(). async-safe (ContextVar:
# изолирован по задаче; gate chain выполняется последовательно в одном event loop).
_GS_CTX: contextvars.ContextVar = contextvars.ContextVar("_gs_ctx", default=None)
# reason → стабильное имя гейта (для группировки в дашборде). Незнакомые → "GATE_"+reason.
_REASON_GATE = {
    "executing": "GATE0_executing", "same_asset_needs_onchain": "GATE0_same_asset",
    "contract_revert_blocked": "GATE0_revert", "cooldown": "GATE0_cooldown",
    "avail_insufficient": "GATE1_avail", "avail_no_price_thin": "GATE1_avail",
    "avail_stale_thin": "GATE1_avail", "pool_exhausted_reactive": "GATE1_avail",
    "pool_exhausted_stale_cache": "GATE1_avail",
    "pool_pre_fire": "GATE2_pool", "balancer_depth_insufficient": "GATE_BAL_depth",
    "size": "GATE4_size", "low_profit": "GATE5_profit", "dust_unprofitable": "GATE5_dust",
    "stale_precompute": "GATE6_stale", "stale_refresh_dust": "GATE6_stale",
    "stale_refresh_low_profit": "GATE6_stale",
    "no_precompute": "GATE7_no_precompute", "no_precompute_dust": "GATE7_no_precompute",
    "no_precompute_low_profit": "GATE7_no_precompute",
    "stale_liq_price": "GATE9_stale", "price_drift": "GATE_drift",
    "pre_event_backoff": "GATE10_preevent", "pre_event_oracle_up": "GATE10_preevent",
    "oracle_block_pending": "GATE10_preevent", "debt_oracle_stale_liq": "GATE10_debt",
    "debt_deep_not_liq": "GATE10_debt", "debt_deep_unverified": "GATE10_debt",
    "oracle_gate_corr_no_data": "GATE11_corr", "oracle_gate_usd_corr_fallback": "GATE11_corr",
    "corr_ratio_gate": "GATE11_corr", "corr_http_not_confirmed": "GATE11_corr",
    "corr_usd_safety_guard": "GATE11_corr", "corr_borderline_not_ready": "GATE11_corr",
    "corr_ws_prefire_block": "GATE11_corr", "corr_coll_ws_unconfirmed": "GATE11_corr",
    "corr_debt_ws_unconfirmed": "GATE11_corr", "corr_onchain_not_liq": "GATE11_corr",
    "corr_onchain_not_liq_reverse": "GATE11_corr", "corr_deep_not_liq": "GATE11_corr",
    "corr_deep_unverified": "GATE11_corr",
    "oracle_not_ready": "GATE12_oracle", "oracle_above_liq_confirmed": "GATE12_oracle",
    "oracle_debt_unconfirmed": "GATE12_oracle", "oracle_fresh_block": "GATE12_oracle",
    "oracle_price_unconfirmed": "GATE12_oracle",
    "svr_applied_unknown": "GATE12s_svr", "svr_price_not_applied": "GATE12s_svr",
    "ws_lead_hard_block": "GATE12_wslead", "oracle_ws_lead_pending": "GATE12_wslead",
    "hf_ge_1_skip": "GATE_HF_GE_1", "hf_ge_1_onchain_safe": "GATE_HF_GE_1",
    "hf_ge_1_verify_pending": "GATE_HF_GE_1",
    "batch_no_nonce": "EXEC_fail", "fire_error": "EXEC_fail", "no_calldata": "EXEC_fail",
    "no_nonce": "EXEC_fail", "race_lost": "EXEC_fail",
}


def _log_gs(
    gate: str,
    skip_reason: str,
    borrower: str,
    coll_symbol: str,
    debt_symbol: str,
    hf: float,
    t_wake: float,
    *,
    oracle_price: float = 0.0,
    liq_price: float = 0.0,
    profit: float = 0.0,
    precompute_age: float = 0.0,
    ws_lead: float | None = None,
    path: str = "A",
    market_id: str | None = None,
    onchain_hf: float | None = None,
    hf_max: float | None = None,
) -> None:
    """Queue a gate-skip event for async DB write. Fire-and-forget — never blocks.

    `market_id`/`onchain_hf`: Morpho-only (P1-1, 2026-08-21) — the skip there is a property
    of ONE market (its own oracle and lltv) and the number that decided it is the
    authoritative on-chain HF, not the model one in `hf`.
    `hf_max`: override of the near-liq log filter. Morpho's model HF is systematically
    BIASED against the market oracle (E4) — a skip at hf_model=1.02 whose on-chain HF is
    0.998 is exactly the row worth keeping, and the Aave-tuned 1.008 cutoff would drop it.
    """
    if hf >= (hf_max if hf_max is not None else _GATE_LOG_HF_MAX):
        return
    _now = time.time()
    _k = f"{borrower[:12]}:{gate}"
    if _now - _gate_skip_throttle.get(_k, 0.0) < _GATE_LOG_THROTTLE_SEC:
        return
    _gate_skip_throttle[_k] = _now
    _ratio = (oracle_price / liq_price) if oracle_price and liq_price else None
    try:
        _gate_skip_queue.put_nowait({
            "gate": gate,
            "skip_reason": skip_reason,
            "borrower": borrower,
            "coll_symbol": coll_symbol,
            "debt_symbol": debt_symbol,
            "hf": hf,
            "path": path,
            "oracle_price": oracle_price or None,
            "liq_price": liq_price or None,
            "oracle_ratio": _ratio,
            "profit": profit or None,
            "precompute_age": precompute_age or None,
            "ws_lead_ms": ws_lead,
            "gate_to_skip_ms": (_now - t_wake) * 1000 if t_wake else None,
            "market_id": market_id,
            "onchain_hf": onchain_hf,
        })
    except _queue_mod.Full:
        pass


def _gate_skip_drain_loop() -> None:
    """Daemon thread: drains _gate_skip_queue → db.insert_liq_gate_skip(). Daily purge TTL 7d."""
    _last_purge = 0.0
    while True:
        try:
            item = _gate_skip_queue.get(timeout=5.0)
        except _queue_mod.Empty:
            _now_p = time.time()
            if _now_p - _last_purge > 86400:
                try:
                    from db import database as _db_gs
                    _db_gs.purge_old_liq_gate_skips(days=7)
                    _last_purge = _now_p
                except Exception:
                    pass
            continue
        try:
            from db import database as _db_gs
            _db_gs.insert_liq_gate_skip(item)
        except Exception:
            pass


def _skip(reason: str) -> None:
    """Increment skip counter + (near-liq) persist gate-skip to DB via _GS_CTX.

    Логирует ВСЕ гейты, не только GATE0. hf>=1.008 → _log_gs выходит мгновенно
    (фильтр внутри), плюс throttle 8с/borrower/gate → стоимость в hot path минимальна.
    Контекст ставится в начале _try_execute_aio; вне его (ctx is None) — только счётчик."""
    _skip_counts[reason] = _skip_counts.get(reason, 0) + 1
    ctx = _GS_CTX.get()
    if ctx is None:
        return
    borrower, coll, debt, hf, t_wake, pos = ctx
    _log_gs(_REASON_GATE.get(reason, "GATE_" + reason), reason, borrower, coll, debt, hf, t_wake,
            oracle_price=get_oracle_price(coll) or 0.0,
            liq_price=getattr(pos, "liq_price", 0.0) or 0.0,
            profit=getattr(pos, "pre_profit", 0.0) or 0.0)


@contextlib.contextmanager
def gate_skip_ctx(borrower: str, coll_symbol: str, debt_symbol: str,
                  hf: float, t_wake: float, pos):
    """FIX-GS-CTX-LEAK (2026-07-26): ctx для _skip() ВНЕ gate chain.

    Пре-фильтры уровня цикла (sniper_loop: executing/cooldown/contract_revert_blocked/
    size/low_profit) вызывают _skip() снаружи `_try_execute_aio` — раньше они писали
    строку с ctx предыдущего заёмщика, теперь (после закрытия течи) писали бы вообще
    ничего. Оборачиваем их сюда, чтобы скип логировался на СВОЕГО заёмщика.
    """
    _token = _GS_CTX.set((borrower, coll_symbol, debt_symbol, hf, t_wake, pos))
    try:
        yield
    finally:
        try:
            _GS_CTX.reset(_token)
        except ValueError:
            _GS_CTX.set(None)


def _drain_skip_log() -> None:
    """Log and reset skip counters."""
    if not _skip_counts:
        return
    parts = [f"{r}={n}" for r, n in sorted(_skip_counts.items(), key=lambda x: -x[1])]
    print(f"[SNIPER] skips/60s: {' '.join(parts)}")
    _skip_counts.clear()


def _stale_requeue_throttle_sec(hf: float) -> float:
    """Tier-based throttle for SKIP_STALE → HOT re-queue. See BUG-83-FOLLOWUP-8."""
    if hf < 0.995:
        return 1.0
    if hf < 1.0:
        return 2.0
    return 5.0


def _emergency_liq_refresh(borrower: str, coll_symbol: str, debt_symbol: str, hf: float) -> None:
    """Emergency liq_price refresh bypassing the breakdown queue (FIX-PROLIV-3)."""
    try:
        from workers.position_breakdown_worker import _try_direct_hf_update as _direct_upd
        ok = _direct_upd(borrower)
        print(
            f"[SNIPER] STALE_EMERGENCY_REFRESH {borrower[:10]}... "
            f"{coll_symbol}/{debt_symbol} HF={hf:.4f} → {'ok' if ok else 'failed'}"
        )
        if not ok and _tg_notifier:
            try:
                # FIX-2.4: send_admin не существует в tg.notifier — алерт молча падал.
                _tg_notifier.send_direct(
                    f"⚠️ STALE_BLOCK >5min: {borrower[:10]}… {coll_symbol}/{debt_symbol} "
                    f"HF={hf:.4f} — emergency refresh FAILED (see [POSITIONS] direct fallback error in log)"
                )
            except Exception:
                pass
    except Exception as _er:
        print(f"[SNIPER] STALE_EMERGENCY_REFRESH error: {_er}")


def _fetch_borderline_hf(borrower: str, coll_symbol: str = "") -> None:
    """Background: call getUserAccountData to verify actual on-chain HF (Gate 11 non-corr).

    BUG-BORDERLINE-WAKE (2026-06-05): при hf < 1.0 вызываем notify_update(coll_symbol) —
    будим scan_loop немедленно (threading.Event thread-safe). Иначе ждём следующего
    oracle update или SNIPER_POLL_MS=2000ms — за это время конкурент уже выстрелил.
    """
    import requests as _req
    try:
        rpc_url = config.RPC_NATIVE or config.RPC_WARM
        if not rpc_url:
            return
        pool_addr = getattr(config, "AAVE_POOL_ADDRESS", "")
        if not pool_addr:
            return
        addr_padded = borrower[2:].lower().zfill(64)
        calldata = "0x" + _GAAD_SELECTOR + addr_padded
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": pool_addr, "data": calldata}, "latest"],
        }
        resp = _req.post(rpc_url, json=payload, timeout=0.5)
        result = resp.json().get("result", "")
        if result and len(result) >= 2 + 6 * 64:
            hf_hex = result[2 + 5 * 64: 2 + 6 * 64]
            hf = int(hf_hex, 16) / 1e18
            with _borderline_hf_lock:
                _borderline_hf_cache[borrower] = (hf, time.time())
            if hf < 1.0 and coll_symbol:
                try:
                    from cache.price_cache import notify_update as _bl_notify
                    _bl_notify(coll_symbol)
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        _borderline_inflight.discard(borrower)


def _fetch_corr_borderline_hf(borrower: str, debt_symbol: str = "") -> None:
    """Background HF check for Gate 11 corr-pair borderline verify (P2 #3).

    BUG-BORDERLINE-WAKE (2026-06-05): при hf < 1.0 вызываем notify_update(debt_symbol) —
    будим scan_loop немедленно (threading.Event thread-safe).
    """
    import requests as _req
    try:
        rpc_url = config.RPC_NATIVE or config.RPC_WARM
        if not rpc_url:
            return
        pool_addr = getattr(config, "AAVE_POOL_ADDRESS", "")
        if not pool_addr:
            return
        addr_padded = borrower[2:].lower().zfill(64)
        calldata = "0x" + _GAAD_SELECTOR + addr_padded
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": pool_addr, "data": calldata}, "latest"],
        }
        resp = _req.post(rpc_url, json=payload, timeout=0.5)
        result = resp.json().get("result", "")
        if result and len(result) >= 2 + 6 * 64:
            hf_hex = result[2 + 5 * 64: 2 + 6 * 64]
            hf = int(hf_hex, 16) / 1e18
            with _borderline_hf_lock:
                _corr_borderline_hf_cache[borrower] = (hf, time.time())
            if hf < 1.0 and debt_symbol:
                try:
                    from cache.price_cache import notify_update as _cbl_notify
                    _cbl_notify(debt_symbol)
                except Exception:
                    pass
    except Exception:
        pass
    finally:
        _corr_borderline_inflight.discard(borrower)


def _sweeper_confirmed(pos, now: float | None = None) -> bool:
    """FIX-2.1 slow-sweeper (2026-06-10, аудит пролива): True если on-chain HF<1
    подтверждён getUserAccountData (attack_refresh / breakdown / receipt re-verify),
    замер свежий (≤ SWEEPER_HF_MAX_AGE_SEC) и HF<1 держится ≥ SWEEPER_MIN_SUB1_AGE_SEC
    (≥2 блока Arbitrum). В этом случае oracle-гейты (ws_lead / unconfirmed / ratio /
    pre-event) не применяются: getUserAccountData — ровно та проверка, которую делает
    Aave при liquidationCall, спорить с ней по WS/CEX-прокси бессмысленно.
    Экономические гейты (profit / dust / pool depth / Gate 9 stale liq_price) остаются."""
    if not getattr(config, "SWEEPER_ENABLED", True):
        return False
    _hf_oc = getattr(pos, "onchain_hf", 0.0)
    if not (0.0 < _hf_oc < 1.0):
        return False
    _n = now if now is not None else time.time()
    if _n - getattr(pos, "onchain_hf_at", 0.0) > getattr(config, "SWEEPER_HF_MAX_AGE_SEC", 15.0):
        return False
    _sub1 = getattr(pos, "onchain_hf_sub1_since", 0.0)
    # FIX-MONOTONIC-SWEEP (2026-06-15): same-asset (coll==debt) — HF price-инвариантен,
    # падение строго монотонно (только начисление), отскока нет → 2-блочный анти-фликер
    # избыточен. Используем SWEEPER_MONOTONIC_SUB1_AGE_SEC (=0) → fire на первом
    # подтверждённом sub-1 вместо +2 блоков опоздания. Прочие пары — прежний guard.
    _same_asset = getattr(pos, "collateral_symbol", "") == getattr(pos, "debt_symbol", "")
    _min_sub1 = getattr(config, "SWEEPER_MONOTONIC_SUB1_AGE_SEC", 0.0) if _same_asset \
        else getattr(config, "SWEEPER_MIN_SUB1_AGE_SEC", 0.5)
    return _sub1 > 0.0 and (_n - _sub1) >= _min_sub1


def _authoritative_pending(asset: str) -> bool:
    """FIX-BORDERLINE-FALLBACK (2026-06-12): пендинг считается авторитетным только
    если он НЕ от fallback-пути (арбитрумный sequencer_feed: карта forwarder→symbol
    врёт в 72% — чужие фиды на shared forwarders). На Base fallback-пендингов нет:
    flashblocks_feed читает лог самого агрегатора, символ однозначен — проверка
    остаётся как страховка, а не как рабочий фильтр. Инцидент 0x4B98 20:41 06-11: fallback-пендинг
    weETH от чужого фида подавил corr borderline проверку — последнюю линию обороны,
    которая остановила бы оба ревёрта одной getUserAccountData."""
    return is_oracle_pending(asset) and not is_oracle_pending_fallback(asset)


# ── FIX-SVR-APPLY (2026-06-12): применённая цена для DualAggregator-фидов ─────
# AaveOracle.getAssetPrice(asset) — ровно то, что Aave читает при liquidationCall,
# ВКЛЮЧАЯ SVR apply-задержку (2-31s+ после AnswerUpdated) и адаптеры. Кэш per-asset
# (один eth_call покрывает все позиции актива), async-refresh по образцу borderline.
# При смене значения — notify_update(asset): scan_loop просыпается в момент
# ПРИМЕНЕНИЯ цены (а не события) — стреляем первыми в правильный блок.
_GET_ASSET_PRICE_SELECTOR = "b3596f07"   # keccak4("getAssetPrice(address)")
# FIX-A (2026-06-14): applied-цена — step-функция. Доверяем store долго (backstop
# 90s покрывает самый широкий round-интервал WETH ~30-70s), но реальную свежесть
# держит warm-полл scheduler'а (~5s). svr_apply_scheduler стучит heartbeat'ом —
# если молчит дольше _APPLIED_SCHED_HEARTBEAT_MAX_SEC, store недостоверен и мы
# деградируем к старому короткому TTL по fallback async-fetch.
_APPLIED_PRICE_VALID_SEC = 90.0          # backstop max-age пока scheduler жив
_APPLIED_PRICE_FALLBACK_TTL = 2.0        # scheduler мёртв → freshness async-fetch
_APPLIED_SCHED_HEARTBEAT_MAX_SEC = 10.0  # >10s тишины ⇒ scheduler dead/restart
_applied_inflight: set[str] = set()
_applied_inflight_lock = threading.Lock()
# symbol → on-chain token address (для getAssetPrice). Coll + debt карты конфига.
_ASSET_TOKEN_ADDR: dict[str, str] = {}
for _addr_cfg, _info_cfg in {**getattr(config, "COLLATERAL_WHITELIST", {}),
                             **getattr(config, "DEBT_TOKENS", {})}.items():
    _sym_cfg = (_info_cfg or {}).get("symbol")
    if _sym_cfg and _sym_cfg not in _ASSET_TOKEN_ADDR:
        _ASSET_TOKEN_ADDR[_sym_cfg] = _addr_cfg


def _get_applied_price(asset: str) -> float | None:
    """Применённая AaveOracle-цена из общего store (step-функция). None означает
    «честно неизвестна» → Gate 12s блокирует (svr_applied_unknown).

    FIX-A (2026-06-14, кейс WBTC): до фикса TTL=1s давал None почти всё время
    между апплаями, хотя on-chain applied-цена статична и известна. Теперь:
      • scheduler жив + актив не в окне apply → доверяем store (backstop 90s);
      • актив в окне неопределённости apply → None (apply в процессе);
      • scheduler мёртв → деградация к короткому fallback-TTL (_fetch_applied_price
        подсеет store async'ом, как до фикса).
    Store пишут svr_apply_scheduler (predictive + warm-полл) И _fetch_applied_price."""
    if applied_scheduler_alive(_APPLIED_SCHED_HEARTBEAT_MAX_SEC):
        if is_applied_uncertain(asset):
            return None
        return get_applied_oracle_price(asset, _APPLIED_PRICE_VALID_SEC)
    # scheduler не поддерживает store → грациозная деградация к async-fetch fallback
    return get_applied_oracle_price(asset, _APPLIED_PRICE_FALLBACK_TTL)


def _apply_window_common(asset: str, borrower: str, now: float) -> tuple[bool, float]:
    """FIX-SVR-APPLY-WINDOW (2026-07-27): общая часть окна применения SVR-цены.

    Момент apply детерминирован (первый блок с ts > event_ts + cutoffTime), а цена
    будущего раунда известна из AnswerUpdated → HF ПОСЛЕ применения считается точно.
    Гейт 12s в этот момент блокирует нас, потому что наше чтение getAssetPrice ещё
    не подтвердило смену — ровно в этом зазоре (≈1 блок) конкуренты забирали позиции
    (замер 2026-07-26: 9 проигрышей / $773 за 30 дней, у всех окно 250 мс).

    Проверяет всё, кроме ценового порога (он зеркальный для coll/debt стороны):
      • окно опубликовано scheduler'ом и мы внутри [apply_ts − lead, apply_ts + trail];
      • есть присайн (без него мы всё равно не успеем — и не стоит рисковать газом);
      • не сработал per-borrower backoff и per-asset kill switch pre-event'а.

    Возвращает (окно_открыто, цена_раунда).
    """
    if not getattr(config, "SVR_APPLY_WINDOW_FIRE", False):
        return False, 0.0
    win = get_apply_window(asset)
    if not win:
        return False, 0.0
    apply_ts, round_price, _rnd = win
    lead = getattr(config, "SVR_APPLY_WINDOW_LEAD_SEC", 0.0)
    trail = getattr(config, "SVR_APPLY_WINDOW_TRAIL_SEC", 2.0)
    if not (apply_ts - lead <= now <= apply_ts + trail):
        return False, round_price
    if round_price <= 0:
        return False, round_price
    if not _presign_cache.has_any(borrower):
        return False, round_price
    if _pre_event_state.is_blocked(borrower) or _is_pre_event_disabled(asset):
        return False, round_price
    return True, round_price


def _apply_window_fire_ok(asset: str, pos, borrower: str, now: float) -> tuple[bool, float]:
    """Коллатеральная сторона: цена ПАДАЕТ → раунд должен быть ниже liq_price
    с запасом depth guard (после применения HF заведомо <1, а не на границе)."""
    ok, round_price = _apply_window_common(asset, borrower, now)
    if not ok:
        return False, round_price
    if getattr(pos, "liq_price", 0.0) <= 0:
        return False, round_price
    depth = getattr(config, "SVR_APPLY_WINDOW_DEPTH_GUARD", 0.999)
    if round_price / pos.liq_price >= depth:
        return False, round_price
    return True, round_price


def _apply_window_fire_ok_debt(asset: str, borrower: str, now: float,
                               required: float) -> tuple[bool, float]:
    """Debt-side зеркало: цена долга РАСТЁТ → раунд должен быть ВЫШЕ порога
    (`debt_liq_price × gate_margin`) с тем же запасом, только инвертированным.

    Последней линией защиты остаётся FIX-C ниже (требование on-chain HF<1 из
    getUserAccountData / borderline-кэша) — мы его НЕ обходим. Оно и есть ground
    truth: к моменту, когда `now > apply_ts`, цена на цепочке уже применена, и
    свежая проверка возвращает HF<1 за ~10 мс. Так что окно снимает только наш
    собственный кэш-лаг, а не подтверждение Aave.
    """
    ok, round_price = _apply_window_common(asset, borrower, now)
    if not ok:
        return False, round_price
    if required <= 0:
        return False, round_price
    depth = getattr(config, "SVR_APPLY_WINDOW_DEPTH_GUARD", 0.999)
    if round_price < required / depth:
        return False, round_price
    return True, round_price


def _fetch_applied_price(asset: str) -> None:
    """Background fallback: AaveOracle.getAssetPrice → общий applied-store.
    Основной источник — svr_apply_scheduler (стреляет в apply-блок); этот путь
    держит store тёплым пока позиция горячая и подстраховывает рестарт scheduler'а."""
    import requests as _req
    try:
        rpc_url = config.RPC_NATIVE or config.RPC_WARM
        oracle_addr = getattr(config, "AAVE_ORACLE_ADDRESS", "")
        token_addr = _ASSET_TOKEN_ADDR.get(asset, "")
        if not rpc_url or not oracle_addr or not token_addr:
            return
        calldata = "0x" + _GET_ASSET_PRICE_SELECTOR + token_addr[2:].lower().zfill(64)
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": oracle_addr, "data": calldata}, "latest"],
        }
        resp = _req.post(rpc_url, json=payload, timeout=0.5)
        result = resp.json().get("result", "")
        if result and len(result) >= 2 + 64:
            price = int(result[2:2 + 64], 16) / 1e8   # AaveOracle BASE_CURRENCY 8 dec
            if price > 0:
                prev = get_applied_oracle_price(asset, max_age_s=float("inf"))
                set_applied_oracle_price(asset, price)
                if prev is None or prev != price:
                    # Цена ПРИМЕНИЛАСЬ (SVR apply-блок) — будим scan_loop немедленно.
                    try:
                        from cache.price_cache import notify_update as _ap_notify
                        _ap_notify(asset)
                    except Exception:
                        pass
    except Exception:
        pass
    finally:
        with _applied_inflight_lock:
            _applied_inflight.discard(asset)


def _submit_applied_price_check_aio(asset: str) -> None:
    """Async-safe запуск _fetch_applied_price (паттерн _submit_borderline_check_aio).
    FIX-A: триггерим fallback-fetch только когда gate-level applied недоступна
    (scheduler мёртв / окно неопределённости) — при живом тёплом store не жжём RPC."""
    if _get_applied_price(asset) is not None:
        return
    with _applied_inflight_lock:
        if asset in _applied_inflight:
            return
        _applied_inflight.add(asset)
    _asyncio.create_task(
        _asyncio.to_thread(_fetch_applied_price, asset),
        name=f"ap_{asset}",
    )


def _corr_ratio_hf(coll_symbol: str, debt_symbol: str, pos, *, oracle: bool) -> float | None:
    """Ratio-based HF proxy for correlated collateral/debt pairs."""
    if not is_correlated_debt_pair(coll_symbol, debt_symbol):
        return None
    corr_liq = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
    if corr_liq <= 0:
        return None
    anchor = debt_symbol
    price_fn = get_oracle_price if oracle else get_price
    coll_p = price_fn(coll_symbol) or 0.0
    anchor_p = price_fn(anchor) or 0.0
    if coll_p <= 0 or anchor_p <= 0:
        return None
    return (coll_p / anchor_p) / corr_liq


def sweep_gate_state_caches(now: float) -> None:
    """Evict stale entries from gate-owned caches. Called from sniper_loop GC tick."""
    with _borderline_hf_lock:
        _bhf_stale = [k for k, (_, ts) in _borderline_hf_cache.items() if now - ts > 30.0]
        for k in _bhf_stale:
            del _borderline_hf_cache[k]
        _cbhf_stale = [k for k, (_, ts) in _corr_borderline_hf_cache.items() if now - ts > 30.0]
        for k in _cbhf_stale:
            del _corr_borderline_hf_cache[k]

    _srl_stale = [k for k, ts in _stale_requeue_last.items() if now - ts > 30.0]
    for k in _srl_stale:
        del _stale_requeue_last[k]

    _brl_stale = [k for k, ts in _bal_requeue_last.items() if now - ts > _BAL_REQUEUE_THROTTLE_SEC]
    for k in _brl_stale:
        del _bal_requeue_last[k]

    _sf_cutoff = now - 600.0
    _sfs_stale = [k for k, ts in _stale_first_seen.items() if ts < _sf_cutoff]
    for k in _sfs_stale:
        del _stale_first_seen[k]
    _sef_stale = [k for k, ts in _stale_emergency_fired.items() if ts < _sf_cutoff]
    for k in _sef_stale:
        del _stale_emergency_fired[k]


def _candidate_score(pos, velocity: float | None, price: float, asset_win_rate: float) -> float:
    """Quick composite score for candidate prioritization (~0ms for 0-5 candidates)."""
    s = 0.0
    s += min(pos.pre_profit, 50.0) * 2.0  # 0-100 pts
    vel_norm = 0.0
    if velocity is not None and velocity < 0:
        vel_norm = min(abs(velocity) / 0.01, 3.0)
        s += vel_norm * 20.0  # 0-60 pts
    proximity = 0.0
    if pos.liq_price > 0:
        proximity = max(1.0 - (price / pos.liq_price), 0.0)
        s += proximity * 100.0  # 0-100 pts
    if vel_norm > 0.3 and proximity > 0:
        ttl_proxy = proximity / vel_norm
        if ttl_proxy < 0.5:
            s += 40.0
        elif ttl_proxy < 1.0:
            s += 20.0
    s += min(pos.debt_amount / 1000.0, 10.0)
    s *= 0.7 + 0.6 * asset_win_rate
    return s


# ── Phase 3: async gate chain helpers ─────────────────────────────────────────

import asyncio as _asyncio  # lazy — не создаёт event loop при import


def _submit_borderline_check_aio(borrower: str, coll_symbol: str = "") -> None:
    """Phase 3 async-safe borderline check — asyncio.create_task вместо thread pool.

    Вызывается как обычная def из async def _try_execute_aio() — работает внутри
    event loop без await. asyncio.create_task() создаёт задачу в текущем loop.
    coll_symbol передаётся в _fetch_borderline_hf для notify_update при hf < 1.0.
    """
    with _borderline_hf_lock:
        cached = _borderline_hf_cache.get(borrower)
    if cached and (time.time() - cached[1]) < _BORDERLINE_HF_TTL:
        return
    if borrower in _borderline_inflight:
        return
    _borderline_inflight.add(borrower)
    _asyncio.create_task(
        _asyncio.to_thread(_fetch_borderline_hf, borrower, coll_symbol),
        name=f"bl_{borrower[:8]}",
    )


def _gate67_onchain_hf(borrower: str, pos, proxy_hf: float, coll_symbol: str) -> float | None:
    """FIX-4.4 (C10): реальный on-chain HF для inline precompute в Gate 6/7.

    До фикса в _g6_precompute/_otf передавался on_chain_hf=hf, где hf — CEX-прокси
    (price/pos.liq_price из _scan_loop), а не getUserAccountData. В
    _precompute_position он решает 50%/100% close factor на границе 0.95
    (aave_close_factor) → неверный DTC → MustNotLeaveDust revert на границе.

    Источники реального HF (свежайший первым):
      1. pos.onchain_hf — attack_refresh/breakdown getUserAccountData (FIX-2.1),
         свежесть ≤ SWEEPER_HF_MAX_AGE_SEC;
      2. borderline-кэш (_fetch_borderline_hf, getUserAccountData, TTL 5s).
    Нет свежего источника → None (precompute падёт на CEX-оценку, НЕ маркируя её
    on-chain); у границы 0.95 запускаем фоновый getUserAccountData — borderline-кэш
    подхватится на следующем тике.
    """
    _n = time.time()
    _oc = getattr(pos, "onchain_hf", 0.0) or 0.0
    if _oc > 0 and _n - (getattr(pos, "onchain_hf_at", 0.0) or 0.0) <= getattr(config, "SWEEPER_HF_MAX_AGE_SEC", 15.0):
        return _oc
    with _borderline_hf_lock:
        _bl = _borderline_hf_cache.get(borrower)
    if _bl and _n - _bl[1] < _BORDERLINE_HF_TTL:
        return _bl[0]
    if abs(proxy_hf - _CLOSE_FACTOR_HF_THRESHOLD) <= 0.02:
        _submit_borderline_check_aio(borrower, coll_symbol)
    return None


def _submit_corr_borderline_check_aio(borrower: str, debt_symbol: str = "") -> None:
    """Phase 3 async-safe corr borderline check."""
    with _borderline_hf_lock:
        cached = _corr_borderline_hf_cache.get(borrower)
    if cached and (time.time() - cached[1]) < _BORDERLINE_HF_TTL:
        return
    if borrower in _corr_borderline_inflight:
        return
    _corr_borderline_inflight.add(borrower)
    _asyncio.create_task(
        _asyncio.to_thread(_fetch_corr_borderline_hf, borrower, debt_symbol),
        name=f"cbl_{borrower[:8]}",
    )


async def _try_execute_aio(*args, **kwargs) -> bool:
    """FIX-GS-CTX-LEAK (2026-07-26): обёртка, гасящая течь _GS_CTX.

    `_try_execute_aio_inner` ставит _GS_CTX и НЕ снимал его. Вызов идёт `await`-ом из
    корутины `sniper_loop._scan_loop`, поэтому ContextVar оставался в контексте
    ВЫЗЫВАЮЩЕГО: любой последующий `_skip()` уровня цикла (executing/cooldown/size/
    low_profit в sniper_loop) писал в `liq_gate_skips` borrower/pair/hf/profit
    ПРЕДЫДУЩЕГО заёмщика. Симптом: 11.8k строк `GATE5_profit low_profit` за сутки с
    profit до $24k при пороге $0–0.5 (разбор ARB/LINK 2026-07-26). Ставим маркер до
    вызова и восстанавливаем прежнее значение после — ctx не переживает вызов.
    """
    _token = _GS_CTX.set(None)
    try:
        return await _try_execute_aio_inner(*args, **kwargs)
    finally:
        try:
            _GS_CTX.reset(_token)
        except ValueError:
            _GS_CTX.set(None)   # токен из другого Context — просто гасим ctx


async def _try_execute_aio_inner(
    borrower: str, pos, coll_symbol: str, debt_symbol: str,
    price: float, hf: float, t_wake: float,
    account, contract_addr: str, effective_min_profit: float,
    effective_drift_max: float = PRICE_DRIFT_MAX,
    is_debt_side: bool = False,
    operator=None,
    oracle_confirmed: bool = False,
) -> bool:
    """Async gate chain — единственный event loop, нет GIL конкуренции.

    Все 16 гейтов — pure in-memory, нет await внутри гейтов.
    Весь gate chain выполняется атомарно в event loop thread.
      - background borderline checks: asyncio.create_task()
      - emergency refresh: asyncio.create_task(asyncio.to_thread(...))
      - fire: await _fire_async_coro()
    """
    # Контекст для логирования ВСЕХ гейт-скипов (читается из _skip()). См. _GS_CTX.
    _GS_CTX.set((borrower, coll_symbol, debt_symbol, hf, t_wake, pos))
    if is_executing(borrower):
        _skip("executing")
        return False

    # FIX-2.1 slow-sweeper: подтверждённый on-chain HF<1 (см. _sweeper_confirmed).
    # Применим к обеим сторонам (coll/debt): liquidationCall проверяет только HF.
    _sweep_ok = _sweeper_confirmed(pos)

    # FIX-5.1 (same-asset): HF пары coll==debt не зависит от цены — все ценовые
    # гейты/прокси (liq_price, oracle ratio) для неё невалидны. Стреляем ТОЛЬКО
    # по подтверждённому on-chain HF<1 (sweeper-доктрина FIX-2.1); liq_price=P/hf —
    # снэпшот для индексов/Gate 9, не триггер. Держим на радаре targets-пути:
    # attack_refresh подсеет onchain_hf и разбудит через add_target.
    if coll_symbol == debt_symbol and not _sweep_ok:
        _skip("same_asset_needs_onchain")
        _add_sniper_target(borrower, ttl=30)
        return False

    if is_contract_revert_blocked(borrower):
        # Oracle-confirmed fires bypass inclusion<0 blocks: oracle is already on-chain,
        # TX cannot land before oracle → inclusion<0 impossible → block irrelevant.
        # FIX-2.1: sweeper-fire тоже — on-chain состояние уже подтверждено,
        # «landing before oracle» неприменимо.
        if (oracle_confirmed or _sweep_ok) and is_incl_blocked(borrower):
            pass  # bypass — oracle confirmed, incl block does not apply
        else:
            _deep_ok = False
            if (not is_debt_side) and pos.liq_price > 0 \
                    and getattr(pos, "pre_profit", 0.0) >= config.DEEP_LIQ_OVERRIDE_MIN_PROFIT_USD:
                if is_correlated_debt_pair(coll_symbol, debt_symbol):
                    _ovr_ratio = _corr_ratio_hf(coll_symbol, debt_symbol, pos, oracle=True)
                    _deep_ok = _ovr_ratio is not None and _ovr_ratio < config.DEEP_LIQ_OVERRIDE_RATIO
                else:
                    _ovr_oc = get_oracle_price(coll_symbol) or 0.0
                    _deep_ok = _ovr_oc > 0 and (_ovr_oc / pos.liq_price) < config.DEEP_LIQ_OVERRIDE_RATIO
            if _deep_ok and try_deep_override(borrower):
                print(f"[SNIPER] DEEP_OVERRIDE {borrower[:10]}... {coll_symbol}/{debt_symbol} "
                      f"hf={hf:.4f} profit=${getattr(pos, 'pre_profit', 0.0):.2f} — bypassing not_liq block")
            else:
                _skip("contract_revert_blocked")  # _skip → _log_gs(GATE0_revert) через _REASON_GATE
                if hf < 1.0 and _tg_notifier \
                        and getattr(pos, "pre_profit", 0.0) >= config.DEEP_LIQ_OVERRIDE_MIN_PROFIT_USD \
                        and _log_throttle.should_log("BLOCKED_NOTIFY", borrower):
                    try:
                        _tg_notifier.notify_execution_blocked(
                            borrower, coll_symbol, debt_symbol, hf,
                            reason="contract_revert_blocked (blacklist)",
                            profit_usd=getattr(pos, "pre_profit", 0.0),
                        )
                    except Exception:
                        pass
                return False

    now = time.time()
    _cd_until = _get_cooldowns().get(borrower, 0)
    if _cd_until > now:
        _skip("cooldown")  # _skip → _log_gs(GATE0_cooldown) через _REASON_GATE
        if hf < 1.0 and _tg_notifier:
            try:
                _tg_notifier.notify_execution_blocked(
                    borrower, coll_symbol, debt_symbol, hf,
                    reason=f"cooldown {_cd_until - now:.0f}s remaining",
                    profit_usd=getattr(pos, "pre_profit", 0.0),
                )
            except Exception:
                pass
        return False

    _gate1_reserve_raw = 0
    if not is_debt_side:
        _asset_exhaust_until = _get_asset_pool_exhausted().get(coll_symbol, 0)
        if _asset_exhaust_until > now:
            _skip("pool_exhausted_reactive")
            return False
        if config.AVAILABILITY_GATE_ENABLED:
            _is_thin = coll_symbol in config.THIN_RESERVE_SYMBOLS
            _avail_age = _availability_cache.get_age(coll_symbol, now)
            _avail_raw = _availability_cache.get_availability(coll_symbol)
            if _avail_age is not None and config.AVAILABILITY_AGE_ALERT_SEC <= _avail_age <= config.AVAILABILITY_MAX_AGE_SEC \
                    and _log_throttle.should_log("AVAIL_AGE_WARN", coll_symbol):
                print(f"[SNIPER] AVAIL_AGE_WARN {coll_symbol} age={_avail_age:.1f}s — util_monitor lagging")
            if _avail_raw is None or _avail_age is None or _avail_age > config.AVAILABILITY_MAX_AGE_SEC:
                _exhaust_until_legacy = _get_asset_pool_exhausted().get(coll_symbol, 0)
                if _exhaust_until_legacy > now:
                    _skip("pool_exhausted_stale_cache")
                    return False
                if _is_thin:
                    _skip("avail_stale_thin")
                    _add_sniper_target(borrower, ttl=5)
                    if _log_throttle.should_log("AVAIL_STALE_THIN", coll_symbol):
                        print(f"[SNIPER] AVAIL_STALE_THIN {coll_symbol} age={_avail_age} — stale cache")
                    return False
            else:
                _info = config.COLLATERAL_WHITELIST.get(config.COLLATERAL_BY_SYMBOL.get(coll_symbol, ""), {})
                _decimals = _info.get("decimals", 18)
                # P2: whitelist is authoritative for liq_bonus; pos.liq_bonus defaults to 0.05
                # and the old `if _bonus_raw is None` branch never fired.
                _wl_bonus = _info.get("liq_bonus")
                _bonus = float(_wl_bonus if _wl_bonus is not None else getattr(pos, "liq_bonus", 0.05))
                from analysis.aave_close_factor import compute_debt_to_cover_usd as _compute_dtc_avl
                # P1: mirror Gate 2 logic — use pre_dtc_usd for partial-liq so we don't require
                # 10× the full close-factor DTC when only pre_dtc_usd will actually be withdrawn.
                _is_partial_g1 = (
                    getattr(pos, "partial_liq_marker", False)
                    and getattr(pos, "pre_dtc_usd", 0.0) > 0
                )
                _debt_to_cover_usd = (
                    pos.pre_dtc_usd if _is_partial_g1
                    else _compute_dtc_avl(pos.debt_amount, MAX_DEBT_USD, health_factor=hf)
                )
                _coll_price_usd = price if price > 0 else (get_price(coll_symbol) or 0.0)
                if _coll_price_usd > 0:
                    _expected_withdraw_underlying_raw = int(
                        _debt_to_cover_usd * (1.0 + _bonus) / _coll_price_usd * (10 ** _decimals)
                    )
                    _margin = config.THIN_RESERVE_SAFETY_MARGIN if _is_thin else config.AVAILABILITY_SAFETY_MARGIN
                    _required = int(_expected_withdraw_underlying_raw * _margin)
                    _reserved = _availability_cache.get_reserved(coll_symbol, now)
                    _avail_eff = _avail_raw - _reserved
                    if _avail_eff < _required:
                        _skip("avail_insufficient")
                        # P0: добавлен лог — в оригинале async-версии лог отсутствовал (слепота).
                        if hf < 1.005:
                            print(
                                f"[SNIPER] AVAIL_BLOCK {borrower[:10]}... {coll_symbol}{' [thin]' if _is_thin else ''} "
                                f"avail={_avail_raw / (10 ** _decimals):.4f} "
                                f"reserved={_reserved / (10 ** _decimals):.4f} "
                                f"need={_required / (10 ** _decimals):.4f} "
                                f"(liq_amount≈{_expected_withdraw_underlying_raw / (10 ** _decimals):.4f}, margin x{_margin})"
                            )
                        return False
                    _gate1_reserve_raw = _expected_withdraw_underlying_raw
                elif _is_thin:
                    _skip("avail_no_price_thin")
                    _add_sniper_target(borrower, ttl=5)
                    return False

    if pos.debt_amount < MIN_DEBT_USD or (
            pos.debt_amount > SKIP_DEBT_USD and not is_correlated_debt_pair(coll_symbol, debt_symbol)):
        _skip("size")
        return False

    # BUG-GATE5-GATE6-ORDER (2026-06-05): Gate 5 ran before Gate 6 inline refresh.
    # Positions with pre_profit=-999999 (pool_too_shallow breakdown) were permanently blocked
    # at Gate 5 even after pool recovered — Gate 6 inline recompute never reached.
    # Fix: Gate 6 (stale recompute) now runs BEFORE Gate 5 (profit check) so that
    # pre_profit is always fresh when Gate 5 evaluates it.
    if pos.pre_computed_at > 0 and (now - pos.pre_computed_at) > PRE_COMPUTE_TTL:
        _stale_age_sec = now - pos.pre_computed_at
        _gate6_refreshed = False
        if hf < config.HF_ATTACK_WINDOW:
            try:
                from workers.position_breakdown_worker import _precompute_position as _g6_precompute
                # FIX-4.4 (C10): hf здесь — CEX-прокси (price/liq_price из _scan_loop),
                # передавать его как on_chain_hf нельзя (комментарий FIX-G6-P1 утверждал
                # обратное тому, что делал код). Реальный HF — из pos.onchain_hf /
                # borderline-кэша; нет свежего → None (+фоновый getUserAccountData у 0.95).
                _g6_precompute(pos, coll_symbol, borrower,
                               on_chain_hf=_gate67_onchain_hf(borrower, pos, hf, coll_symbol))
                if pos.pre_computed_at > 0 and (time.time() - pos.pre_computed_at) < 5.0:
                    # FIX-G6-P2: profit + dust re-check — отсутствовал в async-версии (sync имел).
                    if pos.pre_profit < effective_min_profit:
                        _skip("stale_refresh_low_profit")
                        return False
                    if config.DUST_FILTER_ENABLED:
                        _g6_eth_usd = (
                            get_oracle_price("WETH") or get_price("WETH")
                            or config.DUST_FILTER_FALLBACK_ETH_USD
                        )
                        _g6_gas_usd = (
                            config.DUST_FILTER_GAS_LIMIT
                            * max(0.01, get_gas_price()) * 1e-9
                            * _g6_eth_usd
                        )
                        if pos.pre_profit < _g6_gas_usd * config.DUST_FILTER_PROFIT_GAS_RATIO:
                            _skip("stale_refresh_dust")
                            return False
                    _gate6_refreshed = True
                    if pos.pre_calldata:
                        try:
                            from workers.decision_worker import _try_presign
                            _try_presign(borrower, pos.pre_calldata, GAS_MULTIPLIER_ATTACK)
                        except Exception as _g6_ps_err:
                            if _log_throttle.should_log("G6_PRESIGN_ERR", borrower):
                                print(f"[SNIPER] GATE6_PRESIGN_ERR {borrower[:10]}...: {_g6_ps_err}")
            except Exception:
                pass
        if not _gate6_refreshed:
            _skip("stale_precompute")
            if hf < 1.005:
                _throttle = _stale_requeue_throttle_sec(hf)
                if now - _stale_requeue_last.get(borrower, 0.0) >= _throttle:
                    _stale_requeue_last[borrower] = now
                    try:
                        from queues.positions_queue import add_addresses as _qadd, PRIORITY_HOT as _PHOT
                        _qadd([borrower], priority=_PHOT)
                    except Exception:
                        pass
            return False

    if pos.pre_profit < effective_min_profit:
        _skip("low_profit")
        return False

    if config.DUST_FILTER_ENABLED and pos.pre_computed_at > 0:
        _gas_price_gwei = max(0.01, get_gas_price())
        _eth_p = get_oracle_price("WETH") or get_price("WETH") or config.DUST_FILTER_FALLBACK_ETH_USD
        _est_gas_usd = config.DUST_FILTER_GAS_LIMIT * _gas_price_gwei * 1e-9 * _eth_p
        if pos.pre_profit < _est_gas_usd * config.DUST_FILTER_PROFIT_GAS_RATIO:
            _skip("dust_unprofitable")
            return False

    if pos.pre_computed_at == 0:
        if hf < config.HF_ATTACK_WINDOW:
            try:
                from workers.position_breakdown_worker import _precompute_position as _otf
                # FIX-4.4 (C10): hf — CEX-прокси, НЕ on-chain (FIX-G7-P1 передавал его
                # как on_chain_hf). Реальный HF — pos.onchain_hf / borderline-кэш.
                _otf(pos, coll_symbol, borrower,
                     on_chain_hf=_gate67_onchain_hf(borrower, pos, hf, coll_symbol))
            except Exception as _g7_err:
                # FIX-G7-P3: логируем ошибку precompute вместо молчаливого проглатывания.
                if _log_throttle.should_log("G7_PRECOMPUTE_ERR", borrower):
                    print(f"[SNIPER] GATE7_PRECOMPUTE_ERR {borrower[:10]}...: {_g7_err}")
        if pos.pre_computed_at == 0:
            _skip("no_precompute")
            # FIX-G7-P5: HOT requeue — зеркально gate 6 fail и gate 9.
            # Без этого позиция с HF<1.0 ждёт 30–90s до следующего refresh_worker цикла.
            if hf < config.HF_ATTACK_WINDOW:
                _g7_throttle = _stale_requeue_throttle_sec(hf)
                if now - _stale_requeue_last.get(borrower, 0.0) >= _g7_throttle:
                    _stale_requeue_last[borrower] = now
                    try:
                        from queues.positions_queue import add_addresses as _g7_qadd, PRIORITY_HOT as _g7_hot
                        _g7_qadd([borrower], priority=_g7_hot)
                    except Exception:
                        pass
            return False
        # FIX-G7-P2: profit + dust re-check после inline precompute.
        # Gate 5 выполнялся при pre_computed_at=0 (pre_profit=0.0, dust filter bypassed).
        # После precompute pre_profit обновлён — нужно повторно валидировать.
        if pos.pre_profit < effective_min_profit:
            _skip("no_precompute_low_profit")
            return False
        if config.DUST_FILTER_ENABLED:
            _g7_eth_usd = (
                get_oracle_price("WETH") or get_price("WETH")
                or config.DUST_FILTER_FALLBACK_ETH_USD
            )
            _g7_gas_usd = (
                config.DUST_FILTER_GAS_LIMIT
                * max(0.01, get_gas_price()) * 1e-9
                * _g7_eth_usd
            )
            if pos.pre_profit < _g7_gas_usd * config.DUST_FILTER_PROFIT_GAS_RATIO:
                _skip("no_precompute_dust")
                return False
        if pos.pre_calldata:
            try:
                from workers.decision_worker import _try_presign
                _try_presign(borrower, pos.pre_calldata, GAS_MULTIPLIER_ATTACK)
            except Exception:
                pass

    # Partial liq: always recheck current pool — pool drains fast in cascades.
    # Full liq: skip Gate 2 if precompute is fresh (< 120s).
    _is_precomputed_partial2 = (
        getattr(pos, "partial_liq_marker", False)
        and getattr(pos, "pre_dtc_usd", 0.0) > 0
    )
    _partial_fresh = (
        pos.pre_profit > 0
        and (now - pos.pre_computed_at) < 120.0
        and not _is_precomputed_partial2
    )
    if not _partial_fresh:
        try:
            _bonus_raw2 = getattr(pos, "liq_bonus", None)
            _bonus_fire = 0.05 if _bonus_raw2 is None else float(_bonus_raw2)
            if _is_precomputed_partial2:
                _swap_usd = pos.pre_dtc_usd * (1.0 + _bonus_fire)
            else:
                from analysis.aave_close_factor import compute_debt_to_cover_usd as _dtc_fire
                _debt_cover = _dtc_fire(pos.debt_amount, MAX_DEBT_USD, health_factor=hf)
                _swap_usd = _debt_cover * (1.0 + _bonus_fire)
            from analysis.profit_simulator import fire_swap_capacity_usd as _fc
            _cap = _fc(coll_symbol, debt_symbol)
            if _cap is not None:
                _over = _cap > 0 and _swap_usd > _cap
            else:
                from analysis.dex_liquidity_model import get_pool_tvl as _tvl
                _pool = _tvl(coll_symbol, debt_symbol)
                _thin2 = coll_symbol in config.THIN_RESERVE_SYMBOLS or debt_symbol in config.THIN_RESERVE_SYMBOLS
                _frac = config.POOL_PRE_FIRE_FRACTION_THIN if _thin2 else config.POOL_PRE_FIRE_FRACTION_DEFAULT
                _over = _pool > 0 and _swap_usd > _pool * _frac
            if _over:
                _skip("pool_pre_fire")
                return False
        except Exception:
            pass

    # === Balancer depth re-check (fire-time, 2026-06-03) ===
    if getattr(pos, "pre_use_balancer", False) and getattr(pos, "pre_dtc_usd", 0.0) > 0:
        try:
            from cache.balancer_depth import has_sufficient as _bal_fire_chk
            if not _bal_fire_chk(debt_symbol, pos.pre_dtc_usd,
                                 safety_margin=config.BALANCER_DEPTH_SAFETY_MARGIN):
                _skip("balancer_depth_insufficient")
                # Trigger precompute so next cycle can re-evaluate FL path (Balancer vs Aave).
                # Throttled to avoid queue spam during sustained cascade drain.
                if now - _bal_requeue_last.get(borrower, 0.0) >= _BAL_REQUEUE_THROTTLE_SEC:
                    _bal_requeue_last[borrower] = now
                    try:
                        from queues.positions_queue import add_addresses as _brq, PRIORITY_HOT as _brh
                        _brq([borrower], _brh)
                    except Exception:
                        pass
                return False
        except Exception as _bal_err:
            print(f"[SNIPER] BAL_GATE_ERR {borrower[:10]}... {debt_symbol}: {_bal_err}")

    _is_corr = is_correlated_debt_pair(coll_symbol, debt_symbol)
    # P5 fix: stablecoins use pre_debt_price=1.0 hardcoded in precompute — comparing against
    # oracle price would give false drift (e.g. GHO at $0.97 → 3% drift, false block).
    # Calldata with dtc_price=1.0 over-repays token-wise but Aave caps at close factor → safe.
    _is_stable_debt = config.is_stablecoin(debt_symbol) if debt_symbol else False
    debt_price_drift = 0.0
    if pos.pre_debt_price > 0 and debt_symbol and not _is_stable_debt:
        _cdp = get_price(debt_symbol)
        if _cdp and _cdp > 0:
            debt_price_drift = abs(_cdp - pos.pre_debt_price) / pos.pre_debt_price
            if debt_price_drift > effective_drift_max and not is_debt_side and not _is_corr:
                # P1+P2 fix: HOT requeue to trigger fresh precompute — dtc_wei/mp_wei built
                # on stale pre_debt_price. Without requeue, next attempt waits 30–90s for
                # maintenance breakdown. Gate 13 (0.1%) requeues; Gate 8 (2%) must too.
                _skip("price_drift")
                _drift_throttle = _stale_requeue_throttle_sec(hf)
                if now - _stale_requeue_last.get(borrower, 0.0) >= _drift_throttle:
                    _stale_requeue_last[borrower] = now
                    try:
                        from queues.positions_queue import add_addresses as _dr_add, PRIORITY_HOT as _dr_hot
                        _dr_add([borrower], priority=_dr_hot)
                    except Exception:
                        pass
                return False
            # P4 fix: corr pair anchor drift — Gate 11 handles fire/no-fire via ratio,
            # but dtc_wei/mp_wei depend on absolute anchor price. Don't block (avoid
            # false reject), but requeue so precompute refreshes before next fire.
            elif _is_corr and debt_price_drift > _CORR_ANCHOR_DRIFT_REQUEUE:
                _corr_drift_throttle = _stale_requeue_throttle_sec(hf)
                if now - _stale_requeue_last.get(borrower, 0.0) >= _corr_drift_throttle:
                    _stale_requeue_last[borrower] = now
                    try:
                        from queues.positions_queue import add_addresses as _ca_add, PRIORITY_HOT as _ca_hot
                        _ca_add([borrower], priority=_ca_hot)
                    except Exception:
                        pass
        elif _log_throttle.should_log("DRIFT_NO_PRICE", debt_symbol):
            # P3 fix: price feed has no data — drift check silently bypassed.
            # Logs once per symbol until price_worker delivers a tick.
            print(f"[SNIPER] GATE8_NO_PRICE {debt_symbol} pre={pos.pre_debt_price:.4f} — drift check skipped")

    # FIX-NEVER-INF (2026-07-04): never=inf (дефолт safe_age) на fire-path гейтах —
    # никогда не проставленный liq_price_updated_at обязан считаться STALE, не fresh
    # (never=0.0 тихо обходил Gate 9/12 — ровно то, от чего safe_age по док-те защищает).
    # Сегодня все продюсеры Position штампуют timestamp; это страховка от будущих.
    _liq_age = safe_age(getattr(pos, 'liq_price_updated_at', 0.0), now=now)
    _corr_stale_block = False
    if _liq_age > LIQ_PRICE_MAX_AGE_SEC and _is_corr:
        _ratio_hf_stale = _corr_ratio_hf(coll_symbol, debt_symbol, pos, oracle=True)
        if _ratio_hf_stale is not None and 0.997 <= _ratio_hf_stale < 1.001:
            _corr_stale_block = True
    if (_liq_age > LIQ_PRICE_MAX_AGE_SEC and not _is_corr) or _corr_stale_block:
        _skip("stale_liq_price")
        _sb_throttle = _stale_requeue_throttle_sec(hf)
        if now - _stale_requeue_last.get(borrower, 0.0) >= _sb_throttle:
            _stale_requeue_last[borrower] = now
            try:
                from queues.positions_queue import add_addresses as _qadd2, PRIORITY_HOT as _PHOT2
                _qadd2([borrower], priority=_PHOT2)
            except Exception:
                pass
        if hf < 1.005 or _corr_stale_block:
            _sf_first = _stale_first_seen.get(borrower, 0.0)
            if _sf_first == 0.0:
                _stale_first_seen[borrower] = now
            elif now - _sf_first >= _STALE_EMERGENCY_SEC:
                _sf_last = _stale_emergency_fired.get(borrower, 0.0)
                if now - _sf_last >= _STALE_EMERGENCY_INTERVAL:
                    _stale_emergency_fired[borrower] = now
                    _asyncio.create_task(
                        _asyncio.to_thread(_emergency_liq_refresh, borrower, coll_symbol, debt_symbol, hf)
                    )
        else:
            # FIX-DESIGN7: only clear stale tracker if it is fresh (< 60s).
            # Without this, HF oscillation around 1.005 resets the timer every tick
            # → emergency never fires even if liq_price has been stale for minutes.
            _sf_first = _stale_first_seen.get(borrower, 0.0)
            if _sf_first == 0.0 or now - _sf_first < 60.0:
                _stale_first_seen.pop(borrower, None)
                _stale_emergency_fired.pop(borrower, None)
        return False

    _pre_event_fire = False
    _apply_window_fire = False   # FIX-SVR-APPLY-WINDOW: выстрел в окно применения SVR
    _oracle_p = None

    if _sweep_ok:
        # FIX-2.1 slow-sweeper: on-chain HF<1 подтверждён ≥2 блока — oracle-гейты
        # (debt-side margin / corr ratio / USD ratio / borderline) не применяются.
        # _oracle_p остаётся None → Gate 12b ниже также не срабатывает.
        pass
    # FIX-5.3: убрано мёртвое `and not _pre_event_fire` — флаг безусловно False строкой выше.
    elif is_debt_side and pos.debt_liq_price > 0:
        _oracle_debt_p = get_oracle_price(debt_symbol)
        if _oracle_debt_p is None:
            _skip("oracle_not_ready")
            return False
        _gate_margin, _gate_reason = _compute_debt_oracle_margin(debt_symbol)
        if _oracle_debt_p < pos.debt_liq_price * _gate_margin:
            _skip("oracle_not_ready")
            return False
        # WS-ahead race guard for rising-debt side (analog of gate 12b).
        # WS can deliver round N+1 up to ~250ms before HTTP confirmation.
        # oracle_confirmed=True (Phase 2 via receipt) means on-chain already confirmed.
        # FIX-2.2: позитивное подтверждение — до фикса гейт блокировал только когда
        # confirmed-цена ЗАВЕДОМО ниже порога; при незасеянной confirmed-цене (0.0)
        # выстрел шёл по чистому WS → inclusion<0 revert. Теперь требуем, чтобы
        # HTTP-подтверждённая цена долга была ВЫШЕ debt_liq_price × margin.
        if not oracle_confirmed:
            _last_conf_debt = get_last_http_confirmed_oracle_price(debt_symbol)
            if not (_last_conf_debt > 0 and _last_conf_debt >= pos.debt_liq_price * _gate_margin):
                _skip("oracle_debt_unconfirmed")
                _add_sniper_target(borrower, ttl=60)
                return False
        # FIX-SVR-APPLY (2026-06-12): debt-side зеркало — для Dual-фида рост цены
        # долга применяется Aave с задержкой; стрелять можно только когда
        # ПРИМЕНЁННАЯ цена долга уже выше debt_liq_price × margin.
        if debt_symbol in getattr(config, "SVR_AFFECTED_ASSETS",
                                  getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset())):
            _applied_d = _get_applied_price(debt_symbol)
            _submit_applied_price_check_aio(debt_symbol)
            _need_d = pos.debt_liq_price * _gate_margin
            if _applied_d is None or _applied_d < _need_d:
                # FIX-SVR-APPLY-WINDOW (2026-07-27), debt-side зеркало: тот же
                # зазор, что и на коллатеральной стороне — apply_ts прошёл, наше
                # чтение getAssetPrice ещё нет. Порог инвертирован (цена долга
                # растёт). FIX-C ниже НЕ обходим: он остаётся ground truth.
                _aw_ok_d, _aw_price_d = _apply_window_fire_ok_debt(
                    debt_symbol, borrower, time.time(), _need_d
                )
                if _aw_ok_d:
                    _apply_window_fire = True
                    _pre_event_fire = True   # телеметрия/бэкофф/kill switch — те же
                    print(
                        f"[SNIPER] SVR_APPLY_WINDOW_FIRE_DEBT {borrower[:10]}... "
                        f"{coll_symbol}/{debt_symbol} round=${_aw_price_d:.4f} "
                        f"need=${_need_d:.4f} ratio={_aw_price_d / _need_d:.5f} "
                        f"applied={'unknown' if _applied_d is None else f'${_applied_d:.4f}'} "
                        f"debt_hf={hf:.4f}"
                    )
                elif _applied_d is None:
                    _skip("svr_applied_unknown")
                    _add_sniper_target(borrower, ttl=10)
                    return False
                else:
                    _skip("svr_price_not_applied")
                    _add_sniper_target(borrower, ttl=15)
                    return False

        # FIX-C (2026-06-15, выстрел #658 self-hedge): debt-side liq_price для
        # multi-leg/зацикленных позиций (актив долга держится И в залоге) может
        # занижать порог → ложный fire (Aave HF=1.040, наш debt_hf=0.974). Зеркало
        # corr_deep_unverified: перед debt-side fire требуем on-chain HF<1
        # (getUserAccountData = ground truth), если нет свежего подтверждённого
        # onchain_hf<1 и не sweeper (sweeper уже обошёл бы весь oracle-блок выше).
        # Стоимость ~5-10ms только на первом выстреле холодной позиции; горячие
        # (attack_refresh сеет onchain_hf) проходят мгновенно.
        _hf_oc_ds = getattr(pos, "onchain_hf", 0.0) or 0.0
        _hf_age_ds = time.time() - (getattr(pos, "onchain_hf_at", 0.0) or 0.0)
        _ds_hf_confirmed = (
            _hf_oc_ds > 0
            and _hf_age_ds < getattr(config, "SWEEPER_HF_MAX_AGE_SEC", 15.0)
            and _hf_oc_ds < 1.0
        )
        if not _ds_hf_confirmed:
            with _borderline_hf_lock:
                _ds_bl = _borderline_hf_cache.get(borrower)
            if _ds_bl and (time.time() - _ds_bl[1]) < _BORDERLINE_HF_TTL:
                if _ds_bl[0] >= 1.0:
                    with _borderline_hf_lock:
                        _borderline_hf_cache.pop(borrower, None)
                    _submit_borderline_check_aio(borrower, coll_symbol)
                    _skip("debt_deep_not_liq")
                    _add_sniper_target(borrower, ttl=10)
                    return False
                # cached HF<1.0 → Aave подтвердил ликвидабельность → fire
            else:
                _submit_borderline_check_aio(borrower, coll_symbol)
                _skip("debt_deep_unverified")
                _add_sniper_target(borrower, ttl=30)
                return False

    elif is_correlated_debt_pair(coll_symbol, debt_symbol):
        _ratio_hf = _corr_ratio_hf(coll_symbol, debt_symbol, pos, oracle=True)
        # FIX-CORR-STALE-LIQ (2026-07-02): dynamic buffer for stale liq_price in corr pairs.
        # Reverse-corr pairs (WETH/wstETH, WETH/weETH, WBTC/tBTC) are more sensitive to
        # stale liq_price — require stricter threshold when position data is old
        # (>3s for reverse, >5s for forward).
        _liq_age_corr = safe_age(getattr(pos, 'liq_price_updated_at', 0.0), now=now)  # FIX-NEVER-INF
        _is_reverse_corr = (coll_symbol, debt_symbol) in {
            ("WETH", "wstETH"), ("WETH", "weETH"), ("WETH", "rETH"),
            ("WBTC", "tBTC")
        }
        _stale_threshold_corr = 3.0 if _is_reverse_corr else 5.0
        _corr_ratio_threshold = 0.9997 if _liq_age_corr > _stale_threshold_corr else 1.0

        if _ratio_hf is None:
            _oracle_p_corr = get_oracle_price(coll_symbol)
            if _oracle_p_corr is None:
                _skip("oracle_not_ready")
                return False
            if pos.liq_price <= 0:
                _skip("oracle_gate_corr_no_data")
                return False
            if _oracle_p_corr / pos.liq_price >= HF_EXECUTION_THRESHOLD:
                _skip("oracle_gate_usd_corr_fallback")
                return False
        elif _ratio_hf >= _corr_ratio_threshold:
            _skip("corr_ratio_gate")
            return False
        else:
            # FIX-2.2 (2026-06-10, аудит пролива): Phase 0 corr detection перенесена
            # ВЫШЕ confirm-гейта — доктрина «подтверждённый выстрел» (вне Phase 0 не
            # стрелять без HTTP-подтверждения) не должна убивать pre-event путь
            # (единственный с hit rate 6.7% против 0.9% общих на проливе 06-05).
            # BUG-11 fix: corr Phase 0 must run BEFORE corr_ws_prefire_block because
            # during oracle_pending window ws_lead > 0 (WS oracle ahead of HTTP).
            # le-base Phase 6 cleanup (2026-08-11): inert on Base by default, same
            # as the non-corr PRE_EVENT_FIRE_AIO branch above — see comment there.
            _fast_lane_pef_aio_corr = getattr(config, "PRE_EVENT_FIRE_FAST_LANE", False)
            if (not oracle_confirmed
                    and is_oracle_pending(coll_symbol)
                    and (not config.EXECUTION_PATHS_SIMPLIFIED or _fast_lane_pef_aio_corr)):
                _pef_disabled_corr = _is_pre_event_disabled(coll_symbol)
                _pef_blocked_corr = _pre_event_state.is_blocked(borrower)
                _pef_presigned_corr = _presign_cache.has_any(borrower)
                _pending_p_corr = get_oracle_pending_price(coll_symbol)
                _debt_p_corr = get_oracle_price(debt_symbol) or 0.0
                _ratio_liq_corr = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
                _depth_guard_corr = getattr(config, "PRE_EVENT_CORR_RATIO_DEPTH_GUARD", 0.990)
                _depth_ok_corr = (
                    _pending_p_corr is not None
                    and _debt_p_corr > 0
                    and _ratio_liq_corr > 0
                    and (_pending_p_corr / _debt_p_corr) / _ratio_liq_corr < _depth_guard_corr
                )
                if (_pef_presigned_corr and _depth_ok_corr
                        and not _pef_disabled_corr and not _pef_blocked_corr):
                    _pre_event_fire = True
                    _pending_ratio_c = _pending_p_corr / _debt_p_corr
                    print(
                        f"[SNIPER] PRE_EVENT_FIRE_CORR {borrower[:10]}... {coll_symbol}/{debt_symbol} "
                        f"pending_ratio={_pending_ratio_c:.6f} liq_ratio={_ratio_liq_corr:.6f} "
                        f"depth={_pending_ratio_c/_ratio_liq_corr:.5f} hf={hf:.4f}"
                    )

            # oracle_price_cache uses WS prices 100-250ms ahead of on-chain confirmation.
            # _ratio_hf < 1.0 via WS doesn't mean Aave oracle has committed yet → oracle_lag revert.
            # FIX-2.2: позитивное подтверждение. До фикса гейт блокировал только когда
            # HTTP-ratio ЗАВЕДОМО >= threshold; при незасеянных confirmed-ценах (0.0)
            # выстрел шёл по чистому WS → 86% ревертов inclusion<0 (медиана −403ms).
            # Теперь: вне Phase 0 требуем, чтобы HTTP-подтверждённый ratio был НИЖЕ
            # threshold — иначе ждём подтверждения (Phase 2 oracle_confirmed=True).
            if not oracle_confirmed and not _pre_event_fire:
                _http_c = get_last_http_confirmed_oracle_price(coll_symbol)
                _http_d = get_last_http_confirmed_oracle_price(debt_symbol)
                _crl_chk = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
                _corr_conf_ok = (
                    _http_c > 0 and _http_d > 0 and _crl_chk > 0
                    and (_http_c / _http_d) / _crl_chk < HF_EXECUTION_THRESHOLD
                )
                if not _corr_conf_ok:
                    _skip("corr_http_not_confirmed")
                    _add_sniper_target(borrower, ttl=15)
                    return False
            # BUG-8: WS oracle can update AFTER gate but BEFORE TX inclusion → race revert.
            # Use max(WS, HTTP-confirmed) so if either shows oracle ≥ liq_price × threshold → block.
            # FIX-4.7: guard только для forward-пар (debt = базовый WETH/WBTC). Для
            # reverse- (WETH/wstETH) и cross-LST-пар (weETH/wstETH) ликвидация ratio-driven,
            # USD-логика невалидна (debt_side_utils): USD liq_price ходит вместе с WETH,
            # при росте WETH ratio-ликвидируемая позиция ложно блокировалась
            # (709 скипов corr_usd_safety_guard за сутки пролива 06-05).
            if debt_symbol in ("WETH", "WBTC"):
                _oracle_c_guard = get_oracle_price(coll_symbol) or 0.0
                _http_c_guard   = get_last_http_confirmed_oracle_price(coll_symbol) or 0.0
                _usd_guard_p    = max(_oracle_c_guard, _http_c_guard)
                if pos.liq_price > 0 and _usd_guard_p > 0 and _usd_guard_p / pos.liq_price >= 1.0005:
                    _skip("corr_usd_safety_guard")
                    return False
            _corr_profit = getattr(pos, "pre_profit", 0.0) or 0.0
            # FIX-BORDERLINE-FALLBACK (2026-06-12): fallback-пендинг (чужой фид на
            # shared forwarder) НЕ подавляет borderline — см. _authoritative_pending.
            if (CORR_BORDERLINE_RATIO_MIN > 0.0 and _ratio_hf >= CORR_BORDERLINE_RATIO_MIN
                    and _corr_profit >= _BORDERLINE_MIN_PROFIT
                    and not _authoritative_pending(coll_symbol)):
                with _borderline_hf_lock:
                    _corr_bl = _corr_borderline_hf_cache.get(borrower)
                if _corr_bl and (time.time() - _corr_bl[1]) < _BORDERLINE_HF_TTL:
                    if _corr_bl[0] < 1.0:
                        with _borderline_hf_lock:
                            _corr_borderline_hf_cache.pop(borrower, None)
                    else:
                        _submit_corr_borderline_check_aio(borrower, debt_symbol)  # Phase 3
                        _skip("corr_borderline_not_ready")
                        return False
                else:
                    _submit_corr_borderline_check_aio(borrower, debt_symbol)  # Phase 3
                    _skip("corr_borderline_not_ready")
                    _add_sniper_target(borrower, ttl=180)
                    return False
            # FIX-2.2: Phase 0 corr detection перенесена выше (перед confirm-гейтом).
            if not _pre_event_fire:
                # BUG-2 fix: corr pairs liquidate on RATIO change (coll/debt). Both
                # oracle feeds must be HTTP-confirmed before firing. Original code only
                # checked coll_symbol ws_lead — if weETH (coll) confirmed but wstETH
                # (debt) still WS-ahead, on-chain ratio not yet updated → revert.
                _ws_lead_coll = get_ws_lead_ms(coll_symbol)
                _ws_lead_debt = get_ws_lead_ms(debt_symbol)
                _ws_lead_unknown = (_ws_lead_coll is None or _ws_lead_debt is None)
                _ws_lead_check = max(_ws_lead_coll or 0.0, _ws_lead_debt or 0.0)
                if not oracle_confirmed and (_ws_lead_unknown or _ws_lead_check > 0):
                    _skip("corr_ws_prefire_block")
                    _add_sniper_target(borrower, ttl=15)
                    return False
                # BUG-WETH-REVERSE (2026-06-08): for reverse corr pairs (coll=WETH/WBTC,
                # debt=wstETH/weETH), oracle_confirmed=True means the DEBT oracle confirmed
                # via path_b receipt — NOT the collateral oracle. The WETH/WBTC oracle may
                # still be WS-ahead (concurrent update). corr_ws_prefire_block skips when
                # oracle_confirmed=True → WETH oracle unconfirmed → TX fires before WETH
                # oracle lands on-chain → inclusion=-735ms → not_liquidatable revert.
                # Fix: check coll ws_lead even for oracle_confirmed fires.
                if oracle_confirmed and _ws_lead_coll is not None and _ws_lead_coll > 0:
                    _skip("corr_coll_ws_unconfirmed")
                    _add_sniper_target(borrower, ttl=15)
                    return False
                # FIX-4.5 (R3, зеркало BUG-WETH-REVERSE для debt-ноги): oracle_confirmed
                # подтверждает только ногу, чей receipt видели. Для forward-пар
                # (coll=weETH/wstETH, debt=WETH) debt-нога может быть WS-ahead →
                # ratio посчитан по неподтверждённому WETH → fire до инклюжена
                # WETH-оракула → not_liquidatable revert.
                if oracle_confirmed and _ws_lead_debt is not None and _ws_lead_debt > 0:
                    _skip("corr_debt_ws_unconfirmed")
                    _add_sniper_target(borrower, ttl=15)
                    return False
                # On-chain ratio guard: Aave uses stEthPerToken() directly from the
                # wstETH contract (not the Chainlink wstETH/ETH feed). When
                # stEthPerToken > Chainlink wstETH/ETH rate, our oracle_price_cache
                # underestimates collateral value → our corr_ratio_hf < 1.0 but
                # Aave HF >= 1.0 → revert. The on-chain ratio (from _get_onchain_ratio)
                # reflects exactly what Aave sees. Trust it unconditionally.
                # BUG-CORR-ONCHAIN (2026-06-07): removed ws_lead_check > 100 bypass —
                # it was incorrect: even with ws_lead=0 (Chainlink confirmed), if
                # stEthPerToken >= corr_ratio_liq, Aave HF >= 1.0 → not_liquidatable.
                _on_r = _get_onchain_ratio(coll_symbol)
                _crl_v = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
                # FIX-CRL-DIVERGE (2026-06-12, форензика 0x4B98): corr_ratio_liq из
                # breakdown/fallback (liq_price/anchor) может быть заражён stale-ценами
                # (инцидент: 1.097229 против честного 1.094577 → +0.24% → ложный fire,
                # а guard ниже делил on-chain ratio на тот же заражённый знаменатель —
                # самоссылочно нейтрализован). Инвариант R_onchain/HF_onchain (формула
                # FIX-CORR-RATIO-INVARIANT) не зависит от наших ценовых кэшей. При
                # расхождении >0.1% — самокоррекция: чинит и guard, и будущие fires
                # (брать реальные, не стрелять в фантомы).
                _hf_oc_g11 = getattr(pos, "onchain_hf", 0.0) or 0.0
                _hf_age_g11 = time.time() - (getattr(pos, "onchain_hf_at", 0.0) or 0.0)
                if (_on_r and _on_r[0] > 0 and _crl_v > 0
                        and _hf_oc_g11 > 0 and _hf_age_g11 < 30.0):
                    _crl_inv = _on_r[0] / _hf_oc_g11
                    if _crl_inv > 0 and abs(_crl_v - _crl_inv) / _crl_inv > 0.001:
                        print(
                            f"[SNIPER] CRL_DIVERGE {borrower[:10]}... {coll_symbol}/{debt_symbol} "
                            f"crl={_crl_v:.6f} → invariant={_crl_inv:.6f} "
                            f"(R={_on_r[0]:.6f} hf_oc={_hf_oc_g11:.4f})"
                        )
                        # Этап 1.1: hot-side мутация — тоже через сеттер (поток pos_corr_hot).
                        from cache.position_cache import apply_update as _pos_apply_crl
                        _pos_apply_crl(pos, _stream="pos_corr_hot", corr_ratio_liq=_crl_inv)
                        _crl_v = _crl_inv
                if (_on_r and _on_r[0] > 0 and _crl_v > 0 and _on_r[0] / _crl_v >= 1.0):
                    _skip("corr_onchain_not_liq")
                    _add_sniper_target(borrower, ttl=10)
                    return False
                # FIX-REVERSE-ONCHAIN (2026-06-11, BUG-REVERSE-WSTETH): for reverse pairs
                # (coll=WETH/WBTC, debt=LST), _get_onchain_ratio(coll_symbol) returns None —
                # no contract to poll for plain WETH.
                # Use the debt symbol's on-chain ratio inverted: 1/stEthPerToken ≈ WETH/wstETH.
                # Math: (1/wstETH_ETH) / corr_ratio_liq = HF_onchain → blocks when HF >= 1.0.
                _on_r_d_ok = False
                if _on_r is None and _crl_v > 0:
                    _on_r_d = _get_onchain_ratio(debt_symbol)
                    # FIX-REVERSE-CRL-DIVERGE (2026-06-25): для reverse-пар (coll=WETH/WBTC)
                    # первый CRL_DIVERGE-блок никогда не запускался (_on_r is None → условие
                    # не выполняется). Инвариант: corr_ratio_liq = 1/(R_debt × HF_oc),
                    # зеркало forward-инварианта (R_coll/HF_oc), где R_debt = getRatio(wstETH).
                    # При расхождении >0.1% корректируем corr_ratio_liq на месте — чинит
                    # stale-дрейф, накопившийся между breakdown-циклами (cache_drift).
                    if (_on_r_d and _on_r_d[0] > 0
                            and _hf_oc_g11 > 0 and _hf_age_g11 < 30.0):
                        _crl_inv_rev = 1.0 / (_on_r_d[0] * _hf_oc_g11)
                        if _crl_inv_rev > 0 and abs(_crl_v - _crl_inv_rev) / _crl_inv_rev > 0.001:
                            print(
                                f"[SNIPER] CRL_DIVERGE_REV {borrower[:10]}... {coll_symbol}/{debt_symbol} "
                                f"crl={_crl_v:.6f} → invariant_rev={_crl_inv_rev:.6f} "
                                f"(R_d={_on_r_d[0]:.6f} hf_oc={_hf_oc_g11:.4f})"
                            )
                            from cache.position_cache import apply_update as _pos_apply_crl_rev
                            _pos_apply_crl_rev(pos, _stream="pos_corr_hot", corr_ratio_liq=_crl_inv_rev)
                            _crl_v = _crl_inv_rev
                    if _on_r_d and _on_r_d[0] > 0:
                        _on_r_d_ok = True
                        if (1.0 / _on_r_d[0]) / _crl_v >= 1.0:
                            _skip("corr_onchain_not_liq_reverse")
                            _add_sniper_target(borrower, ttl=10)
                            return False

                # FIX-CORR-DEEP-VERIFY (2026-06-12, форензика ночи 06-12):
                # corr_onchain_not_liq выше структурно НЕ ловит заражённый
                # corr_ratio_liq (делит on-chain ratio на тот же _crl_v → получает
                # ту же неверную «глубину»). Ночь 03:44: weETH/WETH model hf=0.957,
                # Aave HF=1.010 — corr_ratio_liq завышен ~6% из stale breakdown
                # liq_price; CRL-DIVERGE не сработал (onchain_hf несвежий у новых
                # позиций). Для ЛЮБОЙ corr-fire без свежего on-chain HF-подтверждения
                # требуем getUserAccountData (Aave HF = ground truth), независимо от
                # «глубины» ratio. Sweeper (onchain_hf<1 ≥2 блока) обходит весь блок
                # выше; свежий onchain_hf<1.0 = уже Aave HF → fire без verify (реальный
                # депег не тормозим). Стоимость ~5-10ms только на первом выстреле
                # холодной позиции; горячие (attack_refresh сеет onchain_hf) проходят.
                # FIX-REVERSE-GUARD-BYPASS (2026-06-25): для reverse-пар (_on_r is None)
                # corr_onchain_not_liq_reverse не запускается если _on_r_d недоступен
                # (временная RPC-ошибка в _onchain_ratio_worker, стартовый период).
                # При _corr_hf_confirmed bypass оба защитных слоя одновременно молчали →
                # выстрел без on-chain проверки → not_liquidatable (cache_drift фантом).
                # Требуем хотя бы один on-chain guard (_on_r ИЛИ _on_r_d_ok) перед
                # тем как доверять stale onchain_hf и пропускать corr_deep_verify.
                _corr_hf_confirmed = (
                    _hf_oc_g11 > 0
                    and _hf_age_g11 < getattr(config, "SWEEPER_HF_MAX_AGE_SEC", 15.0)
                    and _hf_oc_g11 < 1.0
                    and (_on_r is not None or _on_r_d_ok)
                )
                if not _corr_hf_confirmed:
                    with _borderline_hf_lock:
                        _cdv = _corr_borderline_hf_cache.get(borrower)
                    if _cdv and (time.time() - _cdv[1]) < _BORDERLINE_HF_TTL:
                        if _cdv[0] >= 1.0:
                            with _borderline_hf_lock:
                                _corr_borderline_hf_cache.pop(borrower, None)
                            _submit_corr_borderline_check_aio(borrower, debt_symbol)
                            _skip("corr_deep_not_liq")
                            _add_sniper_target(borrower, ttl=10)
                            return False
                        # cached HF<1.0 → Aave подтвердил ликвидабельность → fire
                    else:
                        _submit_corr_borderline_check_aio(borrower, debt_symbol)
                        _skip("corr_deep_unverified")
                        _add_sniper_target(borrower, ttl=30)
                        return False

    else:
        _oracle_p = get_oracle_price(coll_symbol)
        if pos.liq_price > 0:
            if _oracle_p is None:
                _skip("oracle_not_ready")
                return False
            # FIX-GATE12-STALE-LIQ (2026-06-30): dynamic buffer against stale liq_price.
            # Incident: 0x71BF...F4dF WBTC/USDC HF=0.9996 fire → revert "not_liquidatable"
            # because pos.liq_price was 5-6s old, oracle updated in between.
            # If pos_age > 5s, require stricter buffer (0.99917 vs 0.9997) to account for
            # potential oracle movement during staleness window.
            _liq_age = safe_age(getattr(pos, 'liq_price_updated_at', 0.0), now=now)  # FIX-NEVER-INF
            _g12_threshold = 0.99917 if _liq_age > 5.0 else HF_EXECUTION_THRESHOLD  # +0.053% extra margin for stale
            if _oracle_p / pos.liq_price >= _g12_threshold:
                _oracle_ratio = _oracle_p / pos.liq_price
                _pre_profit = getattr(pos, "pre_profit", 0.0) or 0.0
                # FIX-GATE12-DUAL-BYPASS (2026-06-24): для DualAggregator-активов
                # (WBTC/WETH/…) oracle_price_cache = актуальный Chainlink-раунд, который
                # AaveOracle применяет с задержкой 2-31s. При быстром отскоке (раунд N
                # упал под liq_price и тут же пришёл раунд N+1 выше — в тот же блок)
                # oracle_price_cache показывает раунд N+1, Gate 12 блокирует, а Gate 12s
                # (applied-цена) никогда не достигается. Кейс: WBTC 2026-06-24 17:49
                # (round 123012 applied=$59039 < liq, round 123013 oracle=$59158 > liq;
                # конкурент взял в apply-блоке, наш gate 12 заблокировал по раунду N+1).
                # Фикс: если applied-store подтверждает applied/liq < threshold —
                # пропускаем Gate 12, Gate 12s проводит авторитетную проверку.
                _g12_svr = None
                if (not is_debt_side
                        and coll_symbol in getattr(config, "DUAL_AGGREGATOR_ASSETS",
                                                   frozenset())
                        and not _authoritative_pending(coll_symbol)):
                    _g12_svr = _get_applied_price(coll_symbol)
                _g12_dual_bypass = (
                    _g12_svr is not None
                    and _g12_svr / pos.liq_price < HF_EXECUTION_THRESHOLD
                )
                if not _g12_dual_bypass:
                    # BUG-BORDERLINE-CONFIRMED (2026-06-05): ws_lead=0 → oracle confirmed →
                    # oracle_p = то что Aave читает из Chainlink aggregator latestAnswer().
                    # Borderline getUserAccountData проверка избыточна.
                    # При ws_lead > 0 (WS опережает HTTP): при hf < 1.0
                    # вызываем notify_update() → scan_loop просыпается через 5-10ms (FIX B).
                    _g11_lead = get_ws_lead_ms(coll_symbol)
                    if _g11_lead is not None and _g11_lead <= 0:
                        # BUG-7 fix: ws_lead<=0 means HTTP confirmed. Still block if oracle
                        # is ABOVE liq_price (ratio >= 1.0): position genuinely not liq.
                        if _oracle_ratio >= 1.0:
                            _skip("oracle_above_liq_confirmed")
                            return False
                        # oracle HTTP confirmed AND below liq_price → fire
                    # FIX-BORDERLINE-FALLBACK (2026-06-12): см. _authoritative_pending.
                    elif (_oracle_ratio < _BORDERLINE_RATIO_MAX
                            and _pre_profit >= _BORDERLINE_MIN_PROFIT
                            and not _authoritative_pending(coll_symbol)):
                        with _borderline_hf_lock:
                            _bl_cached = _borderline_hf_cache.get(borrower)
                        if _bl_cached and (time.time() - _bl_cached[1]) < _BORDERLINE_HF_TTL:
                            if _bl_cached[0] < 1.0:
                                with _borderline_hf_lock:
                                    _borderline_hf_cache.pop(borrower, None)
                            else:
                                _submit_borderline_check_aio(borrower, coll_symbol)
                                _skip("oracle_not_ready")
                                return False
                        else:
                            _submit_borderline_check_aio(borrower, coll_symbol)
                            _skip("oracle_not_ready")
                            _add_sniper_target(borrower, ttl=180)
                            return False
                    else:
                        _skip("oracle_not_ready")
                        return False
                # _g12_dual_bypass=True → applied подтверждает → пропускаем в Gate 12s
            elif hf >= 1.0 and not is_debt_side:
                _hf10_profit = getattr(pos, "pre_profit", 0.0) or 0.0
                if _hf10_profit < _BORDERLINE_MIN_PROFIT:
                    _skip("hf_ge_1_skip")
                    return False
                with _borderline_hf_lock:
                    _hf10_cached = _borderline_hf_cache.get(borrower)
                if _hf10_cached and (time.time() - _hf10_cached[1]) < _BORDERLINE_HF_TTL:
                    if _hf10_cached[0] >= 1.0:
                        _submit_borderline_check_aio(borrower, coll_symbol)  # Phase 3
                        _skip("hf_ge_1_onchain_safe")
                        return False
                    with _borderline_hf_lock:
                        _borderline_hf_cache.pop(borrower, None)
                else:
                    _submit_borderline_check_aio(borrower, coll_symbol)  # Phase 3
                    _skip("hf_ge_1_verify_pending")
                    _add_sniper_target(borrower, ttl=180)
                    return False

    # FIX-2.2 (2026-06-10): Phase 0 detection перенесена ПЕРЕД Gate 12b — иначе
    # ужесточённый confirm-гейт (ниже) глушил бы pre-event путь, который по
    # построению стреляет ДО подтверждения.
    # le-base Phase 6 cleanup (2026-08-11): PRE_EVENT_FIRE_FAST_LANE = False и
    # EXECUTION_PATHS_SIMPLIFIED = True по дефолту → эта ветка уже недостижима
    # в рантайме (path_a был отключён ещё 2026-06-10 на Arbitrum, A/B 0/15 vs
    # 3/3 reactive). Kairos EL, под который этот путь изначально проектировался,
    # на Base не существует (docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md) — код
    # оставлен как inert scaffolding, редизайн (нужен ли pre-event путь на Base
    # и на основе какого сигнала, напр. Flashblocks) — отдельная сессия.
    _fast_lane_pef_aio = getattr(config, "PRE_EVENT_FIRE_FAST_LANE", False)
    if (not oracle_confirmed and not _sweep_ok
            and not is_debt_side and not is_correlated_debt_pair(coll_symbol, debt_symbol)
            and is_oracle_pending(coll_symbol)
            and (not config.EXECUTION_PATHS_SIMPLIFIED or _fast_lane_pef_aio)):
        _pre_event_disabled = _is_pre_event_disabled(coll_symbol)
        _pre_event_borrower_blocked = _pre_event_state.is_blocked(borrower)
        _cex_p = get_price(coll_symbol) or 0.0
        _has_presigned = _presign_cache.has_any(borrower)
        _cex_confirms = _cex_p > 0 and pos.liq_price > 0 and (_cex_p / pos.liq_price) < HF_EXECUTION_THRESHOLD
        _pending_oracle_p = get_oracle_pending_price(coll_symbol)
        _oracle_going_up = _pending_oracle_p is not None and _pending_oracle_p > pos.liq_price
        _depth_guard_aio = getattr(config, "PRE_EVENT_FIRE_DEPTH_GUARD", 0.995)
        _has_depth_aio = (
            not config.EXECUTION_PATHS_SIMPLIFIED
            or (
                _pending_oracle_p is not None
                and pos.liq_price > 0
                and _pending_oracle_p / pos.liq_price < _depth_guard_aio
            )
        )
        if (_has_presigned and _cex_confirms and _has_depth_aio
                and not _pre_event_disabled and not _pre_event_borrower_blocked
                and not _oracle_going_up):
            _pre_event_fire = True
            print(
                f"[SNIPER] PRE_EVENT_FIRE_AIO {borrower[:10]}... {coll_symbol}/{debt_symbol} "
                f"keeper_TX_in_feed cex=${_cex_p:.4f} liq=${pos.liq_price:.4f} "
                f"pending=${_pending_oracle_p:.4f} "
                f"ratio={_pending_oracle_p/pos.liq_price:.5f} hf={hf:.4f}"
            )
        else:
            _add_sniper_target(borrower, ttl=15)
            if _pre_event_borrower_blocked:
                _skip("pre_event_backoff")
                return False
            if _oracle_going_up:
                _skip("pre_event_oracle_up")
                return False
            if not _has_presigned:
                _skip("oracle_block_pending")
                return False
            _skip("pre_event_depth_guard" if not _has_depth_aio else "oracle_block_pending")
            return False

    # Gate 12b — FIX-2.2: позитивное подтверждение («доктрина подтверждённого
    # выстрела»). До фикса гейт блокировал ТОЛЬКО когда HTTP-подтверждённая цена
    # была ЗАВЕДОМО выше liq_price (negative-only); при незасеянной confirmed-цене
    # (0.0 после рестарта / тихий фид) выстрел шёл по чистому WS/CEX-прокси →
    # 187/217 ревертов inclusion<0 на проливе 06-05 (медиана −403ms). Теперь вне
    # Phase 0 / oracle_confirmed / sweeper требуем confirmed-цену НИЖЕ
    # FIX-SVR-APPLY (2026-06-12): для DualAggregator-фидов (WETH/WBTC/LINK/ARB/AAVE)
    # подтверждённый РАУНД ≠ применённая цена — AaveOracle отстаёт на 2-31s+.
    # Fire разрешён только когда ПРИМЕНЁННАЯ цена ниже liq_price × threshold.
    # Пре-евент НЕ исключён намеренно: для Dual-актива fire «в pending-окно»
    # корректен только если ПРЕДЫДУЩАЯ применённая цена уже ниже liq (каскад дошёл) —
    # иначе гарантированный not_liquidatable (кейс 0x4B98 18:08 inclusion=-113ms).
    # corr-пары не затронуты (_oracle_p=None в corr-ветке): WETH-лаг ratio-нейтрален.
    # При смене applied-цены _fetch_applied_price сам будит scan_loop (notify_update) —
    # стреляем в момент применения, не теряя первенства.
    # FIX-SVR-LST-COMPOSITE (2026-06-12): SVR_AFFECTED_ASSETS ⊇ DUAL ∪ {weETH/wstETH/rETH} —
    # on-chain подтверждено, что getAssetPrice(LST) флипается в apply-блоке WETH
    # (наследует SVR-задержку). Закрывает зазор LST/стейбл пар (weETH/USDC и т.п.).
    if (not is_debt_side and pos.liq_price > 0 and _oracle_p is not None
            and coll_symbol in getattr(config, "SVR_AFFECTED_ASSETS",
                                       getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset()))):
        _applied_p = _get_applied_price(coll_symbol)
        _submit_applied_price_check_aio(coll_symbol)   # держим кэш тёплым к apply-блоку
        _blocked_12s = (
            _applied_p is None
            or _applied_p / pos.liq_price >= HF_EXECUTION_THRESHOLD
        )
        if _blocked_12s:
            # FIX-SVR-APPLY-WINDOW (2026-07-27): единственное послабление — окно
            # применения. Вне его гейт остаётся fail-closed, как и был.
            # time.time(), а не `now` со старта чейна: гейт 6 может съесть десятки мс
            # inline-пересчётом, а окно живёт секунды — сверяться надо по факту.
            _aw_ok, _aw_price = _apply_window_fire_ok(coll_symbol, pos, borrower, time.time())
            if _aw_ok:
                _apply_window_fire = True
                _pre_event_fire = True   # телеметрия/бэкофф/бypass 12b и 15 — те же
                print(
                    f"[SNIPER] SVR_APPLY_WINDOW_FIRE {borrower[:10]}... "
                    f"{coll_symbol}/{debt_symbol} round=${_aw_price:.4f} "
                    f"liq=${pos.liq_price:.4f} ratio={_aw_price / pos.liq_price:.5f} "
                    f"applied={'unknown' if _applied_p is None else f'${_applied_p:.4f}'} hf={hf:.4f}"
                )
            elif _applied_p is None:
                _skip("svr_applied_unknown")
                _add_sniper_target(borrower, ttl=10)
                return False
            else:
                _skip("svr_price_not_applied")
                _add_sniper_target(borrower, ttl=15)
                return False

    # liq_price × HF_EXECUTION_THRESHOLD.
    if (not is_debt_side and pos.liq_price > 0 and _oracle_p is not None
            and not _pre_event_fire):
        _last_confirmed_p = get_last_http_confirmed_oracle_price(coll_symbol)
        _conf_below = (
            _last_confirmed_p > 0
            and _last_confirmed_p / pos.liq_price < HF_EXECUTION_THRESHOLD
        )
        if not _conf_below:
            # BUG-12 fix: Gate 12b borderline bypass disabled when WS oracle still leads HTTP.
            # Original bypass: if borderline check (getUserAccountData "latest") returned
            # hf < 1.0, assume Aave already sees the new price → skip oracle_unconfirmed gate.
            # Problem at cascade: borderline_hf_cache had a fresh (<1s) entry from a check
            # done when WS oracle already updated oracle_price_cache, but AaveOracle on-chain
            # still reads old Chainlink round → borderline call returned hf < 1.0 using WS price
            # (oracle_price_cache, not latestAnswer()). Gate 12b bypassed → TX flew → REVERT.
            # Fix: only allow bypass when ws_lead <= 0 (HTTP confirmed = AaveOracle matches).
            with _borderline_hf_lock:
                _bl_g12 = _borderline_hf_cache.get(borrower)
            _ws_lead_g12 = get_ws_lead_ms(coll_symbol)
            _ws_still_leading = (_ws_lead_g12 is None or _ws_lead_g12 > 0)
            _bl_confirms = (
                not _ws_still_leading  # bypass only when HTTP confirmed (ws_lead <= 0)
                and _bl_g12 is not None
                and (time.time() - _bl_g12[1]) < 1.0
                and _bl_g12[0] < 1.0
            )
            if not _bl_confirms:
                # Запускаем фоновую on-chain проверку: если Aave уже видит HF<1,
                # borderline-кэш разбудит scan_loop и следующий тик выстрелит.
                _submit_borderline_check_aio(borrower, coll_symbol)
                _skip("oracle_price_unconfirmed")
                _add_sniper_target(borrower, ttl=60)
                return False

    if not is_debt_side and not _is_corr and pos.debt_price_at_breakdown > 0:
        _curr_debt_p = get_oracle_price(debt_symbol) or 0.0
        if _curr_debt_p > 0:
            _debt_drift = abs(_curr_debt_p - pos.debt_price_at_breakdown) / pos.debt_price_at_breakdown
            if _debt_drift > 0.001:
                # FIX-4.6 (Gate 13): на проливе WETH-долг дрейфует на 0.1% за секунды —
                # skip+requeue давал перманентный цикл для всех пар с WETH-долгом
                # (позиция возвращалась с новым drift и снова блокировалась).
                # dtc_wei токен-номинирован и от цены не зависит (аудит: «dtc_wei
                # пересчёт корректен — цена сокращается»); стареют profit/mp_wei —
                # пересчитываем inline (паттерн Gate 6) вместо блока. Старый skip-путь
                # остаётся fallback'ом, если пересчёт не дал свежего precompute.
                _g13_refreshed = False
                if hf < config.HF_ATTACK_WINDOW:
                    try:
                        from workers.position_breakdown_worker import _precompute_position as _g13_pre
                        _g13_pre(pos, coll_symbol, borrower,
                                 on_chain_hf=_gate67_onchain_hf(borrower, pos, hf, coll_symbol))
                        if pos.pre_computed_at > 0 and (time.time() - pos.pre_computed_at) < 5.0 \
                                and pos.pre_profit >= effective_min_profit:
                            # dtc/mp пересчитаны по живой цене долга (_get_live_debt_usd) —
                            # фиксируем новую базу для drift-проверки.
                            pos.debt_price_at_breakdown = _curr_debt_p
                            _g13_refreshed = True
                    except Exception:
                        pass
                if not _g13_refreshed:
                    _skip("debt_oracle_stale_liq")
                    try:
                        from queues.positions_queue import add_addresses as _bh, PRIORITY_HOT as _bh_h
                        _bh([borrower], priority=_bh_h)
                    except Exception:
                        pass
                    return False

    if (not is_debt_side and not is_correlated_debt_pair(coll_symbol, debt_symbol)
            and not _pre_event_fire and not _sweep_ok):
        _fresh_age = get_oracle_update_age_ms(coll_symbol)
        if _fresh_age is not None and _fresh_age < _ORACLE_FRESH_MS:
            _lead = get_ws_lead_ms(coll_symbol)
            if not is_oracle_pending(coll_symbol) and (_lead is None or _lead >= 100):
                _add_sniper_target(borrower, ttl=5)
                _skip("oracle_fresh_block")
                return False

    # FIX-G16-CORR (2026-06-11, аудит WS_LEAD_LST stuck): Phase 0 corr fires
    # (PRE_EVENT_FIRE_CORR) по дизайну стреляют В pending-окно (depth-guard +
    # presign, лучший hit rate 6.7% на проливе 06-05) — USD ws_lead для них
    # нерелевантен (HF ratio-инвариантен) и hard-block убивал весь путь, когда
    # lead залипал (16:07-16:09 жил кандидат weETH/WETH hf=1.0020 profit=$20.9k).
    # Обычные corr-fires при lead>0 блокируются раньше собственными гейтами
    # (corr_ws_prefire_block / corr_coll_ws_unconfirmed / corr_debt_ws_unconfirmed),
    # non-corr pre-event остаётся под hard-block'ом (кейс FIX-PROLIV-DIAG-1).
    # FIX-SVR-APPLY-WINDOW (2026-07-27): выстрел в apply-окно исключён из ws_lead-гейта
    # по той же причине, что и corr Phase 0. К моменту применения раунд висит в WS уже
    # ~30s (cutoffTime) → ws_lead заведомо больше hard-block'а и убил бы весь путь.
    # Здесь опережение WS не риск, а само условие: применение уже произошло on-chain.
    if hf < 1.005 and not _sweep_ok and not _apply_window_fire and not (_is_corr and _pre_event_fire):
        _gate_lead = get_ws_lead_ms(coll_symbol if not is_debt_side else debt_symbol)
        _ws_lead_hard_ms = getattr(config, "WS_LEAD_HARD_BLOCK_MS", 1000.0)
        if _gate_lead is not None and _gate_lead > _ws_lead_hard_ms:
            _skip("ws_lead_hard_block")
            return False
        _gate_tag = "PASS_RISKY" if (_gate_lead is not None and _gate_lead > 500) else "PASS"
        _gate_asset = coll_symbol if not is_debt_side else debt_symbol
        if _gate_tag == "PASS_RISKY" and is_oracle_pending(_gate_asset):
            _skip("oracle_ws_lead_pending")
            return False

    if not try_claim(borrower):
        _skip("race_lost")
        return False

    if _gate1_reserve_raw > 0:
        _availability_cache.reserve(coll_symbol, _gate1_reserve_raw, time.time(), config.AVAILABILITY_RESERVATION_TTL_SEC)

    if operator is not None:
        _sign_account = operator
        _op_addr = operator.address
        nonce = _op_pool.allocate_nonce_for(operator)
        def _reset_lane_nonce(n):
            _op_pool.reset_nonce_for(operator, n)
    else:
        _sign_account = account
        _op_addr = ""
        nonce = allocate_nonce(1)
        def _reset_lane_nonce(n):
            from cache.execution_state import reset_nonce as _rn
            _rn(n)

    if nonce < 0:
        from cache.execution_state import clear_execution as _ce_no_nonce
        _ce_no_nonce(borrower)
        _skip("no_nonce")
        return False

    try:
        # FIX-1.8: headroom для подписи. ⚠️ "overpay бесплатен" — Arbitrum-специфика,
        # НЕ верна на Base (движок шлёт legacy tx, полный gasPrice списывается) —
        # см. предупреждение у config.GAS_FIRE_HEADROOM (Phase 5 §5.3b, 2026-08-05).
        from cache.gas_cache import get_fire_gas_price_wei as _fire_gas
        gas_price_wei = _fire_gas(GAS_MULTIPLIER_ATTACK)
        raw_tx = None if operator is not None else _presign_cache.get(borrower, nonce, gas_price_wei)

        if not raw_tx:
            pre_calldata = pos.pre_calldata
            if not pre_calldata:
                _skip("no_calldata")
                from cache.execution_state import clear_execution as _clr_exec
                _reset_lane_nonce(nonce)
                _clr_exec(borrower)
                return False
            tx = {
                "to": contract_addr, "data": pre_calldata,
                "gas": GAS_LIMIT_LIQUIDATION, "gasPrice": gas_price_wei,
                "nonce": nonce, "chainId": CHAIN_ID,
            }
            signed = _sign_account.sign_transaction(tx)
            raw_tx = bytes(signed.raw_transaction)

        if config.SNIPER_DRY_RUN:
            t_done = time.time()
            from cache.execution_state import clear_execution as _dry_clr
            _reset_lane_nonce(nonce)
            _dry_clr(borrower)
            print(f"[DRY_RUN] FIRE {borrower[:10]}... HF={hf:.4f} [{EXEC_PATH_SNIPER_LOOP}]")
            return True

        _record_fire(coll_symbol)
        t_send = time.time()
        precompute_age = now - pos.pre_computed_at
        if is_debt_side and getattr(pos, "debt_liq_price", 0.0) > 0:
            oracle_price_at_send = get_oracle_price(debt_symbol)
            liq_price_at_send = pos.debt_liq_price
        else:
            oracle_price_at_send = get_oracle_price(coll_symbol)
            liq_price_at_send = pos.liq_price
        oracle_gate_ratio = (
            oracle_price_at_send / liq_price_at_send
            if oracle_price_at_send and liq_price_at_send and liq_price_at_send > 0 else None
        )
        _dtc_usd = 0.0
        if getattr(pos, "pre_dtc_wei", 0) > 0:
            try:
                from cache.price_cache import get_price as _gp
                _debt_price = _gp(debt_symbol) or 1.0
                # FIX-5.3 (аудит пролива): decimals из DEBT_TOKENS по адресу — у DAI 18,
                # а не 6 (dtc_usd для DAI в forensics/TG завышался в 1e12).
                _debt_dec = config.DEBT_TOKENS.get(
                    getattr(pos, "debt_asset", "") or "", {}
                ).get("decimals", 6 if debt_symbol in ("USDC", "USDT", "USDC.e") else 18)
                _dtc_usd = pos.pre_dtc_wei / (10 ** _debt_dec) * _debt_price
            except Exception:
                pass
        _liq_price_age_s = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now, never=0.0)
        if is_correlated_debt_pair(coll_symbol, debt_symbol):
            _corr_ratio_liq = getattr(pos, "corr_ratio_liq", 0.0)
            _onchain_r = _get_onchain_ratio(coll_symbol)
            if _corr_ratio_liq > 0 and _onchain_r and _onchain_r[0] > 0:
                _ratio_hf2 = _onchain_r[0] / _corr_ratio_liq
                _trigger_reason = "ratio_depeg" if _ratio_hf2 < 1.0 else (
                    "oracle_lag" if _liq_price_age_s < 30 else "cache_drift")
            else:
                _trigger_reason = "oracle_lag" if _liq_price_age_s < 30 else "cache_drift"
        else:
            _trigger_reason = "standard"
        if _sweep_ok:
            # FIX-2.1: форензика — fire по подтверждённому on-chain HF, а не по цене.
            _trigger_reason = "onchain_sweep"
        if _apply_window_fire:
            # FIX-SVR-APPLY-WINDOW: fire по предсказанному моменту применения SVR-цены.
            _trigger_reason = "svr_apply_window"

        _exec_path = (
            EXEC_PATH_W_APPLY_WINDOW     if _apply_window_fire else
            EXEC_PATH_A_PRE_EVENT        if _pre_event_fire else
            EXEC_PATH_B_ORACLE_CONFIRMED if oracle_confirmed else
            EXEC_PATH_S_SWEEPER          if _sweep_ok else
            EXEC_PATH_SNIPER_LOOP
        )

        # le-base Phase 6 cleanup (2026-08-11): removed "Phase 0 multi-operator
        # simultaneous Kairos fire" — existed specifically to multiply Kairos EL
        # ordering slots (KEY1..KEY4 presigned TXs submitted alongside primary),
        # no Base equivalent exists (docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md).
        # Phase 6 review (2026-08-11): вызываемая отсюда sniper_broadcast
        # .fire_presigned_multi_aio и питавшая её presigned_tx_cache.get_all_presigned
        # тоже удалены — без Express Lane одновременная отправка с 5 EOA не даёт
        # ordering-преимущества на FIFO-секвенсоре Base.

        # Phase 3: await _fire_async_coro — no daemon thread, forensics in hot_main loop
        await _fire_async_coro(
            raw_tx, borrower, pos.pre_profit, hf,
            t_send, t_wake, coll_symbol, debt_symbol,
            _exec_path, precompute_age, debt_price_drift, nonce,
            oracle_price_at_send, liq_price_at_send, oracle_gate_ratio,
            debt_to_cover_usd=_dtc_usd,
            liq_bonus=getattr(pos, "liq_bonus", 0.05),
            liq_price_age_s=_liq_price_age_s,
            trigger_reason=_trigger_reason,
            pre_event=_pre_event_fire,
            operator_address=_op_addr,
        )
        return True
    except Exception as _fire_err:
        print(f"[SNIPER] sign/fire error {borrower[:10]}: {_fire_err}")
        from cache.execution_state import clear_execution as _ce_fire
        if nonce >= 0:
            _reset_lane_nonce(nonce)
        _ce_fire(borrower)
        _skip("fire_error")
        return False


def _batch_corr_member_ok(
    pos,
    coll_symbol: str,
    debt_symbol: str,
    *,
    borrower: str = "",
    http_c: float,
    http_d: float,
    onchain_ratio: float,
    usd_guard_p: float,
) -> bool:
    """FIX-5.4: per-member Gate 11 ratio-логика для corr-пар в batch (замена B-5 USD-gate).

    Зеркало single-path corr-ветки _try_execute_aio (без Phase 0 / borderline-async —
    у batch их нет, borderline-band члены просто дропаются в single-fire):
      1. corr_ratio_liq > 0 — без него ratio-логика невозможна;
      2. oracle ratio_hf < HF_EXECUTION_THRESHOLD (Gate 11 corr_ratio_gate);
      3. ratio_hf вне borderline-band [CORR_BORDERLINE_RATIO_MIN, 1.0) — single-path
         гоняет асинхронный getUserAccountData, batch такого пути не имеет;
      4. HTTP-confirmed ratio обеих ног < HF_EXECUTION_THRESHOLD (corr_http_not_confirmed,
         доктрина FIX-2.2 — позитивное подтверждение);
      5. on-chain ratio guard: stEthPerToken()/exchangeRate ≥ corr_ratio_liq →
         Aave видит HF≥1 → дроп (corr_onchain_not_liq);
      6. forward-пары (debt=WETH/WBTC): corr_usd_safety_guard 1.0005 (FIX-4.7 —
         reverse/cross-LST идут мимо, USD-логика для них невалидна).
    """
    _crl = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
    if _crl <= 0:
        return False
    _ratio_hf = _corr_ratio_hf(coll_symbol, debt_symbol, pos, oracle=True)
    if _ratio_hf is None or _ratio_hf >= HF_EXECUTION_THRESHOLD:
        return False
    if CORR_BORDERLINE_RATIO_MIN > 0.0 and _ratio_hf >= CORR_BORDERLINE_RATIO_MIN:
        return False
    if not (http_c > 0 and http_d > 0 and (http_c / http_d) / _crl < HF_EXECUTION_THRESHOLD):
        return False
    if onchain_ratio > 0 and onchain_ratio / _crl >= 1.0:
        return False
    if debt_symbol in ("WETH", "WBTC") and usd_guard_p > 0:
        _lp = float(getattr(pos, "liq_price", 0.0) or 0.0)
        if _lp > 0 and usd_guard_p / _lp >= 1.0005:
            return False
    # FIX-BATCH-CORR-DEEP-VERIFY (2026-06-12, форензика ночи 06-12): шаги 2/5 делят
    # на _crl и наследуют ошибку заражённого corr_ratio_liq (зазор класса 2 —
    # фантомные batch-fire 03:44, HF on-chain 1.01-1.03 при model 0.957). Single-path
    # закрыт FIX-CORR-DEEP-VERIFY (async getUserAccountData), но batch стреляет
    # fire-or-drop без async. Требуем НЕЗАВИСИМОЕ on-chain HF<1 подтверждение
    # (свежий onchain_hf от attack_refresh ИЛИ corr-borderline кэш). Нет — дропаем
    # член из batch; single-path подхватит его с полным deep-verify.
    _n = time.time()
    _hf_oc = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
    _hf_age = _n - (getattr(pos, "onchain_hf_at", 0.0) or 0.0)
    if _hf_oc > 0 and _hf_age < getattr(config, "SWEEPER_HF_MAX_AGE_SEC", 15.0):
        return _hf_oc < 1.0   # свежий Aave HF — авторитетно (fire если <1, drop если ≥1)
    if borrower:
        with _borderline_hf_lock:
            _bl = _corr_borderline_hf_cache.get(borrower)
        if _bl and (_n - _bl[1]) < _BORDERLINE_HF_TTL:
            return _bl[0] < 1.0
        _submit_corr_borderline_check_aio(borrower, debt_symbol)
    return False   # нет независимого on-chain подтверждения → не батчим (single-path verify)


async def _try_execute_batch_aio(
    batch: list,            # [(borrower, pos, score), ...] — gate-pre-filtered
    coll_symbol: str,
    debt_symbol: str,
    account,
    contract_addr: str,
    t_wake: float,
    oracle_confirmed: bool = False,
) -> bool:
    """
    Build and fire liquidateManyBalancer() for N positions sharing debt_symbol.

    All batch members must have pre_use_balancer=True (Balancer 0% FL constraint).
    Returns True if TX was submitted. Returns False → caller fires singles normally.

    Mitigations implemented:
      B-1/B-2: fresh precompute + Balancer FL only (drop non-Balancer members)
      B-3:     gas estimate cap — trim batch to fit BATCH_GAS_LIMIT
      B-4:     Balancer pool depth for total dtc_usd — trim until fits
      B-5:     oracle depth guard for unconfirmed fires — drop borderline members
      B-6:     atomic try_claim per member — drop already-executing members
    """
    if not getattr(config, "BATCH_ENABLED", True):
        return False

    # FIX-5.1: same-asset пары (coll==debt) не батчим — USD-прокси B-5 для них
    # невалиден (HF price-инвариантен); fire только sweeper-путём single-fire.
    if coll_symbol == debt_symbol:
        return False

    # FIX-5.4 (2026-06-10, заменяет FIX-1.1 `return False`): corr-пары снова
    # batch-eligible, но судятся ratio-логикой Gate 11 per-member (см.
    # _batch_corr_member_ok в B-5 ниже), а не USD-ratio. Условие входа: ОБЕ ноги
    # HTTP-confirmed (ws_lead<=0) — у batch нет pre-event/sweeper исключений
    # доктрины «подтверждённый выстрел» (FIX-2.2), и corr_ws_prefire_block /
    # BUG-WETH-REVERSE требуют подтверждения обеих ног (coll И debt).
    _is_corr_batch = is_correlated_debt_pair(coll_symbol, debt_symbol)
    if _is_corr_batch:
        _wl_c_b = get_ws_lead_ms(coll_symbol)
        _wl_d_b = get_ws_lead_ms(debt_symbol)
        if _wl_c_b is None or _wl_c_b > 0 or _wl_d_b is None or _wl_d_b > 0:
            return False

    # FIX-1.4 (2026-06-10): пара на паузе после 3 batch-ревертов за 10 мин
    # (вина в batch не атрибутируется → вместо blacklist primary глушим batch
    # по паре; single-fire ниже продолжает работать с полным gate chain).
    try:
        from services.receipt_collector import is_batch_pair_blocked as _bpb
        if _bpb(coll_symbol, debt_symbol):
            return False
    except Exception:
        pass

    _batch_min = getattr(config, "BATCH_MIN_SIZE", 2)
    _batch_max = getattr(config, "BATCH_MAX_SIZE", 5)
    _gas_limit = getattr(config, "BATCH_GAS_LIMIT", 2_500_000)
    _depth_thr = getattr(config, "BATCH_ORACLE_DEPTH_THRESHOLD", 0.980)

    if len(batch) < _batch_min:
        return False

    now = time.time()

    # GATE B-1 + B-2: require fresh precompute AND Balancer FL path
    valid: list[tuple] = []
    for borrower, pos, _score in batch[:_batch_max * 2]:
        if len(valid) >= _batch_max:
            break
        if not getattr(pos, "pre_use_balancer", False):
            continue  # B-2: skip Aave-FL positions (different contract call)
        if not getattr(pos, "pre_dtc_wei", 0):
            continue
        if not getattr(pos, "pre_swap_path", None):
            continue
        if not getattr(pos, "collateral_asset", None) or not getattr(pos, "debt_asset", None):
            continue
        if now - getattr(pos, "pre_computed_at", 0) > PRE_COMPUTE_TTL:
            continue  # B-1: stale precompute
        # FIX-1.2 (2026-06-10): Gate 9 для batch. Single-fire блокирует
        # stale liq_price (>120s), batch до фикса — нет: позиция из
        # BUG-STALE-CAP сценария (age 1000s+) в batch стреляла по
        # устаревшему liq_price → not_liquidatable на весь batch TX.
        if safe_age(getattr(pos, "liq_price_updated_at", 0.0),
                    now=now) > LIQ_PRICE_MAX_AGE_SEC:  # FIX-NEVER-INF
            continue  # B-1: stale liq_price (gate 9 parity)
        valid.append((borrower, pos))

    if len(valid) < _batch_min:
        return False

    # GATE B-3: gas estimate — trim to fit gas limit
    _PER_POS_GAS = 500_000  # weETH/LST large-amount V3 swaps cross many ticks (raised from 380k)
    _est_gas = 100_000 + len(valid) * _PER_POS_GAS
    if _est_gas > _gas_limit:
        n_fit = max(_batch_min, (_gas_limit - 100_000) // _PER_POS_GAS)
        valid = valid[:n_fit]
    if len(valid) < _batch_min:
        return False

    # GATE B-4: Balancer pool depth for total dtc_usd
    _total_dtc_usd = sum(getattr(p, "pre_dtc_usd", 0.0) for _, p in valid)
    try:
        from cache.balancer_depth import has_sufficient as _bal_batch_chk
        while len(valid) >= _batch_min:
            if _bal_batch_chk(
                debt_symbol, _total_dtc_usd,
                safety_margin=config.BALANCER_DEPTH_SAFETY_MARGIN,
            ):
                break
            valid.pop()  # trim lowest-score member (list is already sorted by score DESC)
            _total_dtc_usd = sum(getattr(p, "pre_dtc_usd", 0.0) for _, p in valid)
        if len(valid) < _batch_min:
            return False
    except Exception:
        pass  # no depth data → proceed best-effort

    # GATE B-5: oracle depth — drop borderline members
    # oracle_confirmed=True: still apply HF_EXECUTION_THRESHOLD (0.9999) to block
    # positions within 0.01% of liq_price (prone to on-chain HF > 1.0 revert due
    # to 200ms TX propagation and debt interest accrual).
    # oracle_confirmed=False: strict _depth_thr (0.980) = must be ≥2% below liq_price.
    # FIX-5.4: corr-пары судятся ratio-логикой Gate 11 per-member вместо USD-ratio
    # (C1: USD-gate для corr — полный обход Gate 11, источник BUG-CROSS-LST).
    _oracle_p = get_oracle_price(coll_symbol) or get_price(coll_symbol) or 0.0
    if _is_corr_batch:
        _http_c_b5 = get_last_http_confirmed_oracle_price(coll_symbol) or 0.0
        _http_d_b5 = get_last_http_confirmed_oracle_price(debt_symbol) or 0.0
        _on_r_b5 = _get_onchain_ratio(coll_symbol)
        # FIX-BATCH-REVERSE-ONCHAIN (2026-06-24): для reverse corr пар (WETH/wstETH,
        # WBTC/tBTC) coll не является LST → _get_onchain_ratio(coll) = None →
        # on-chain ratio guard (B-5 step 5) пропускался полностью → ложные batch-fire.
        # Зеркало single-fire Gate 11 (line ~1399): fallback на debt_symbol.
        if not (_on_r_b5 and _on_r_b5[0] > 0):
            _on_r_b5 = _get_onchain_ratio(debt_symbol)
        _on_ratio_b5 = _on_r_b5[0] if (_on_r_b5 and _on_r_b5[0] > 0) else 0.0
        _usd_guard_b5 = max(_oracle_p, _http_c_b5)
        valid = [
            (b, p) for b, p in valid
            if _batch_corr_member_ok(
                p, coll_symbol, debt_symbol, borrower=b,
                http_c=_http_c_b5, http_d=_http_d_b5,
                onchain_ratio=_on_ratio_b5, usd_guard_p=_usd_guard_b5,
            )
        ]
    elif _oracle_p > 0:
        if oracle_confirmed:
            _exec_thr = getattr(config, "HF_EXECUTION_THRESHOLD", 0.9999)
            valid = [
                (b, p) for b, p in valid
                if p.liq_price <= 0 or _oracle_p / p.liq_price < _exec_thr
            ]
        else:
            valid = [
                (b, p) for b, p in valid
                if p.liq_price <= 0 or _oracle_p / p.liq_price < _depth_thr
            ]
    if len(valid) < _batch_min:
        return False

    # GATE B-6: claim all members atomically (drop already-executing members)
    from cache.execution_state import clear_execution as _ce_batch
    claimed: list[tuple] = []
    for borrower, pos in valid:
        if try_claim(borrower):
            claimed.append((borrower, pos))

    if len(claimed) < _batch_min:
        for _cb, _ in claimed:
            _ce_batch(_cb)
        return False

    # BUILD batch calldata
    nonce = -1
    try:
        from analysis.calldata_encoder import encode_liquidate_many_balancer as _enc_many_bal
        _borrowers = [b for b, _ in claimed]
        _colls     = [p.collateral_asset for _, p in claimed]
        _debt_addr = claimed[0][1].debt_asset
        _dtc_list  = [int(p.pre_dtc_wei) for _, p in claimed]
        _paths     = [bytes(p.pre_swap_path) for _, p in claimed]
        _total_mp  = max(0, sum(int(getattr(p, "pre_mp_wei", 0) or 0) for _, p in claimed))
        _deadline  = int(now) + getattr(config, "TX_DEADLINE_SEC", 30)

        batch_calldata = _enc_many_bal(
            borrowers=_borrowers,
            collateral_assets=_colls,
            debt_asset=_debt_addr,
            debt_amounts=_dtc_list,
            swap_paths=_paths,
            total_min_profit_wei=_total_mp,
            deadline=_deadline,
        )
    except Exception as _ce:
        print(f"[BATCH] calldata error ({coll_symbol}/{debt_symbol}): {_ce}")
        for _cb, _ in claimed:
            _ce_batch(_cb)
        return False

    # SIGN
    _est_gas = 100_000 + len(claimed) * 500_000  # recalc after claim trim; 380k→500k: weETH/LST large-amount V3 swaps cross many ticks
    try:
        # FIX-1.8: headroom для подписи batch TX (см. get_fire_gas_price_wei).
        # ⚠️ То же предупреждение, что и на одиночном пути выше: "overpay бесплатен" —
        # Arbitrum-специфика, НЕ верна на Base (legacy tx, полный gasPrice списывается),
        # см. config.GAS_FIRE_HEADROOM (Phase 5 §5.3b, 2026-08-05). На batch-пути цена
        # ошибки выше — множится на число позиций в TX.
        from cache.gas_cache import get_fire_gas_price_wei as _fire_gas_b
        gas_price_wei = _fire_gas_b(GAS_MULTIPLIER_ATTACK)
        nonce = allocate_nonce(1)
        if nonce < 0:
            for _cb, _ in claimed:
                _ce_batch(_cb)
            _skip("batch_no_nonce")
            return False

        tx = {
            "to": contract_addr,
            "data": batch_calldata,
            "gas": _est_gas,
            "gasPrice": gas_price_wei,
            "nonce": nonce,
            "chainId": CHAIN_ID,
        }
        signed = account.sign_transaction(tx)
        raw_tx = bytes(signed.raw_transaction)
    except Exception as _se:
        print(f"[BATCH] sign error ({coll_symbol}/{debt_symbol}): {_se}")
        for _cb, _ in claimed:
            _ce_batch(_cb)
        if nonce >= 0:
            from cache.execution_state import reset_nonce as _rn_batch
            _rn_batch(nonce)
        return False

    if config.SNIPER_DRY_RUN:
        for _cb, _ in claimed:
            _ce_batch(_cb)
        from cache.execution_state import reset_nonce as _dry_rn_batch
        _dry_rn_batch(nonce)
        print(
            f"[DRY_RUN] BATCH x{len(claimed)} {coll_symbol}/{debt_symbol} "
            f"[{'+'.join(b[:8] for b, _ in claimed[:3])}...]"
        )
        return True

    _record_fire(coll_symbol)
    t_send = time.time()
    _total_profit = sum(getattr(p, "pre_profit", 0.0) or 0.0 for _, p in claimed)

    _primary_pos = claimed[0][1]
    _oracle_p    = get_oracle_price(coll_symbol) or get_price(coll_symbol) or 0.0
    _primary_hf  = (_oracle_p / _primary_pos.liq_price) if (_primary_pos.liq_price > 0 and _oracle_p > 0) else 0.0

    print(
        f"[BATCH_FIRE] x{len(claimed)} {coll_symbol}/{debt_symbol} "
        f"profit=${_total_profit:.0f} nonce={nonce} "
        f"[{'+'.join(b[:8] for b, _ in claimed[:3])}...]"
    )

    from workers.sniper_broadcast import _fire_batch_async_coro as _fba
    await _fba(
        raw_tx=raw_tx,
        claimed=list(claimed),
        total_profit=_total_profit,
        t_send=t_send,
        t_wake=t_wake,
        coll_symbol=coll_symbol,
        debt_symbol=debt_symbol,
        nonce=nonce,
        oracle_confirmed=oracle_confirmed,
        primary_hf=_primary_hf,
    )
    return True
