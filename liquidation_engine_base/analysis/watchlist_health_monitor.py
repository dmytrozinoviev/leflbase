"""
Watchlist Health Monitor — Stage 5 (Watchlist Drift Risk).

Tracks the freshness of each position in watchlist_cache.
Positions become stale because:
  - Interest accrual increases debt → HF drifts down without price change
  - User repays debt (HF improves — we may attempt a NOT_LIQUIDATABLE tx)
  - User supplies/withdraws collateral
  - Another bot partially liquidates the position

Key metrics:
  position_age:     seconds since last on-chain refresh via position_breakdown_worker
  estimated_drift:  approximate HF shift from interest accrual since last refresh
  stale_count:      positions older than WATCHLIST_MAX_AGE_SEC

Drift estimation formula:
  HF drift ≈ borrow_rate_per_sec × age_sec
  At 5% APY: ~0.00000159% per second, ~0.00095% per minute, ~0.057% per hour
  Positions near HF=1.0 need refresh if drift > 0.3% (WATCHLIST_DRIFT_REFRESH_PCT)

Usage:
    # After position_breakdown_worker refreshes a position:
    touch_position(borrower)

    # Periodically (called by watchlist_watchdog):
    stale = get_stale_positions()
    drift_heavy = get_high_drift_positions()
    stats = get_health_stats()
"""

import threading
import time
import statistics

from config import WATCHLIST_MAX_AGE_SEC

_WATCHLIST_DRIFT_REFRESH_PCT: float = 0.003  # kept for API compat; not used by watchdog (Audit26)

_lock = threading.Lock()
_refresh_times: dict[str, float] = {}  # borrower → last refresh epoch

_DEFAULT_BORROW_RATE_APY = 0.05  # 5% conservative estimate


def touch_position(borrower: str) -> None:
    """Mark a borrower's position as freshly refreshed from on-chain data."""
    with _lock:
        _refresh_times[borrower] = time.time()


def touch_position_spread(borrower: str, max_spread_sec: float) -> None:
    """Set last refresh time to a random point in [now - max_spread_sec, now].

    Used at startup to spread initial timestamps across a window so all positions
    don't become stale simultaneously (thundering herd after WATCHLIST_MAX_AGE_SEC).
    """
    import random
    with _lock:
        _refresh_times[borrower] = time.time() - random.uniform(0, max_spread_sec)


def remove_position(borrower: str) -> None:
    """Remove a borrower's tracking entry (liquidated or fully repaid)."""
    with _lock:
        _refresh_times.pop(borrower, None)


def get_position_age(borrower: str) -> float:
    """
    Returns seconds since last on-chain refresh for this borrower.
    Returns 9999.0 if position has never been refreshed (force refresh).
    """
    ts = _refresh_times.get(borrower)
    if ts is None:
        return 9999.0
    return time.time() - ts


def estimate_hf_drift(age_sec: float, borrow_rate_apy: float = _DEFAULT_BORROW_RATE_APY) -> float:
    """
    Estimate fractional HF change due to interest accrual over age_sec.
    Returns absolute fraction (e.g., 0.002 = 0.2% HF drift).
    Conservative: assumes 5% APY regardless of actual asset borrow rate.
    """
    rate_per_sec = borrow_rate_apy / (365 * 24 * 3600)
    return rate_per_sec * age_sec


def get_stale_positions(max_age_sec: float | None = None) -> list[str]:
    """
    Returns borrower addresses whose positions are older than max_age_sec.
    Defaults to WATCHLIST_MAX_AGE_SEC from config.
    """
    threshold = max_age_sec if max_age_sec is not None else WATCHLIST_MAX_AGE_SEC
    now = time.time()
    with _lock:
        return [b for b, ts in _refresh_times.items() if (now - ts) > threshold]


def get_high_drift_positions(drift_threshold: float | None = None) -> list[str]:
    """
    Returns borrowers whose estimated HF drift exceeds drift_threshold.
    Defaults to WATCHLIST_DRIFT_REFRESH_PCT from config.
    """
    threshold = drift_threshold if drift_threshold is not None else _WATCHLIST_DRIFT_REFRESH_PCT
    now = time.time()
    with _lock:
        return [
            b for b, ts in _refresh_times.items()
            if estimate_hf_drift(now - ts) >= threshold
        ]


def get_health_stats() -> dict:
    """
    Aggregate watchlist health statistics for monitoring / TG /watchlist_health.

    Returns:
        total           — total tracked positions
        stale_count     — positions older than WATCHLIST_MAX_AGE_SEC
        avg_age_sec     — average position age in seconds
        max_age_sec     — oldest position age
        avg_drift_pct   — average estimated HF drift in percent
        max_drift_pct   — worst-case HF drift in percent
    """
    now = time.time()
    with _lock:
        if not _refresh_times:
            return {
                "total": 0, "stale_count": 0,
                "avg_age_sec": 0, "max_age_sec": 0,
                "avg_drift_pct": 0, "max_drift_pct": 0,
            }

        ages   = [now - ts for ts in _refresh_times.values()]
        stale  = sum(1 for a in ages if a > WATCHLIST_MAX_AGE_SEC)
        drifts = [estimate_hf_drift(a) * 100 for a in ages]

        return {
            "total":         len(ages),
            "stale_count":   stale,
            "avg_age_sec":   round(statistics.mean(ages), 1),
            "max_age_sec":   round(max(ages), 1),
            "avg_drift_pct": round(statistics.mean(drifts), 4),
            "max_drift_pct": round(max(drifts), 4),
        }
