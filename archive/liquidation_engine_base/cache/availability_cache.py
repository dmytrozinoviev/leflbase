"""
Availability cache — per-asset Aave reserve liquid balance (raw underlying units).

Populated by `aave_utilization_monitor` (extended in 2026-05-04 size-aware fix).
Read by `sniper_gates._try_execute_aio()` collateral-side path to gate fires by actual
withdrawable liquidity, instead of binary util>=99.5% threshold.

Stored as int (raw token units, e.g. wei for 18-decimal tokens). None = not yet
populated. Per-asset key is the symbol (e.g. "WETH"), matching the convention of
COLLATERAL_BY_SYMBOL.

⚠️ STALENESS INVARIANT (WARM P1 #16): get_availability() returns the raw value with
NO embedded staleness (unlike balancer_depth.get_balance(), which returns None when
stale). Any consumer MUST gate the value by get_age(sym, now) <= AVAILABILITY_MAX_AGE_SEC
before using it for size-aware decisions. Both current consumers (sniper_loop Gate 1
and predictive path) do this correctly — a future third consumer
must too, or it will compute on a frozen value if aave_utilization_monitor hangs.

⚠️ SOURCE (GATE1 audit 2026-05-30 #1): populated EXCLUSIVELY by `aave_utilization_monitor`
(single Multicall ~UTILIZATION_POLL_SEC=5s), NOT by position_breakdown_worker/pos. The
size-aware GATE 1 freshness is therefore tied to util_monitor health (heartbeat at its
loop top, WARM F5). pos only supplies liq_bonus.

⚡ SOFT-RESERVATION (GATE1 audit 2026-05-30 #2 — cascade double-spend): N near-simultaneous
fires on the SAME collateral each compared their withdraw against ONE shared availability
snapshot (updated ≤5s, allowed ≤30s) → sum of withdraws could exceed availableLiquidity →
a burst of `pool_no_liquidity` reverts on our OWN parallel fires + a 6h reactive self-block
of that reserve. reserve()/get_reserved() add an in-memory, TTL-bounded decrement: each fire
reserves its expected_withdraw_underlying at claim time; subsequent GATE 1 checks in the same
window see `avail − reserved`. TTL (AVAILABILITY_RESERVATION_TTL_SEC) is the cleanup — by the
time it expires util_monitor has re-polled the post-fire balance, and a reverted fire's reserve
just lapses harmlessly. No explicit release needed (and none keyed per-tx, to avoid freeing a
sibling fire's reservation).
"""

import threading

_lock: threading.Lock = threading.Lock()
_avail: dict[str, int] = {}        # symbol → raw underlying balance held by aToken
_updated_at: dict[str, float] = {} # symbol → ts of last update
# symbol → list[(expiry_ts, raw_units)] — in-flight soft reservations (GATE1 #2)
_reservations: dict[str, list] = {}


def set_availability(symbol: str, raw_units: int, ts: float) -> None:
    with _lock:
        _avail[symbol] = int(raw_units)
        _updated_at[symbol] = ts
    try:
        from cache.boundary_stats import bump as _bstats_bump
        _bstats_bump("avail_write")
    except Exception:
        pass


def get_availability(symbol: str) -> int | None:
    with _lock:
        return _avail.get(symbol)


def get_age(symbol: str, now: float) -> float | None:
    with _lock:
        ts = _updated_at.get(symbol)
        return (now - ts) if ts is not None else None


def reserve(symbol: str, raw_units: int, now: float, ttl: float) -> None:
    """GATE1 #2: soft-reserve `raw_units` of `symbol` availability for `ttl` seconds.
    Called at fire commit (post-claim). Self-expiring — no explicit release."""
    if raw_units <= 0:
        return
    with _lock:
        lst = _reservations.setdefault(symbol, [])
        lst[:] = [(exp, amt) for (exp, amt) in lst if exp > now]   # prune expired
        lst.append((now + ttl, int(raw_units)))


def get_reserved(symbol: str, now: float) -> int:
    """Sum of non-expired soft reservations for `symbol` (prunes on read)."""
    with _lock:
        lst = _reservations.get(symbol)
        if not lst:
            return 0
        lst[:] = [(exp, amt) for (exp, amt) in lst if exp > now]
        if not lst:
            _reservations.pop(symbol, None)
            return 0
        return sum(amt for (_, amt) in lst)


def get_available_net(symbol: str, now: float) -> int | None:
    """availableLiquidity − in-flight reservations (floored at 0). None if not populated.
    Use this (not get_availability) for size-aware GATE 1 to avoid cascade double-spend."""
    with _lock:
        raw = _avail.get(symbol)
    if raw is None:
        return None
    return max(0, raw - get_reserved(symbol, now))


def snapshot() -> dict[str, int]:
    with _lock:
        return dict(_avail)
