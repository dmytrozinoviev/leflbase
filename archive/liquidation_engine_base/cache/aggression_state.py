"""
Aggression State — shared channel between fragility_worker and sniper_loop.

When fragility_worker detects cascade_probability > threshold, it activates
aggression mode with a full behavior profile — not just min_profit, but also
drift tolerance, tx/tick limit, and trigger buffer multiplier.

Plan 10: single scalar (min_profit only).
Plan 11 ШАГ 4: full AggressionProfile — changes ENTIRE sniper behavior during cascade.

Thread-safe: fragility_worker writes, sniper_loop reads.
"""

import threading
import time
from dataclasses import dataclass


@dataclass
class AggressionProfile:
    """Full behavior profile for aggressive mode.

    Zero values mean "use config default".
    """
    min_profit: float = 0.0         # 0 = use config.MIN_PROFIT_USD
    drift_max: float = 0.0          # 0 = use PRICE_DRIFT_MAX (0.02)
    max_tx_per_tick: int = 0        # 0 = use MAX_TX_PER_TICK (3)
    trigger_buffer_mul: float = 1.0  # multiplier on PREDICTIVE_TRIGGER_BUFFER
    max_candidates_per_tick: int = 0  # B-4 (2026-05-23): 0 = use MAX_CANDIDATES_PER_TICK (10)


# Default profile (no overrides)
_DEFAULT_PROFILE = AggressionProfile()

_lock = threading.Lock()
_aggression_until: float = 0.0
_profile: AggressionProfile = _DEFAULT_PROFILE

# P2 #27 (2026-05-30): cap on CONTINUOUS aggression duration. fragility_worker re-calls
# activate_aggression() every scan (~30s) with duration_sec=60 while cascade_p > 0.7, so a
# single large position + 2 borderline neighbours can renew aggression indefinitely (hours).
# Aggression rewrites ENTIRE sniper behaviour (min_profit, drift, tx/tick, trigger) — it is a
# short cascade boost, not a steady state. Track when the CURRENT continuous run began and
# refuse to extend past the ceiling; after the ceiling the window lapses and a mandatory
# cooldown must pass before a fresh run may begin (otherwise it would re-arm on the next scan
# with a ~0s gap, defeating the cap on a persistent borderline cascade).
_aggression_started_at: float = 0.0
_aggression_blocked_until: float = 0.0   # no new run may start before this wall-clock time
_AGGRESSION_MAX_TOTAL_SEC = 600.0        # 10 min ceiling on one uninterrupted aggression run
_AGGRESSION_COOLDOWN_SEC = 300.0         # 5 min forced quiet period after a capped run


def activate_aggression(
    duration_sec: float = 60.0,
    min_profit: float = 1.0,
    profile: AggressionProfile | None = None,
) -> None:
    """Activate aggression mode for `duration_sec` seconds.

    If `profile` is provided, it takes precedence over `min_profit`.
    Backward-compatible: `activate_aggression(60.0, 1.0)` still works.

    P2 #27: a continuous run is capped at _AGGRESSION_MAX_TOTAL_SEC. Once the cap is hit the
    call becomes a no-op so the active window lapses, then _AGGRESSION_COOLDOWN_SEC must pass
    before a fresh run may begin. Prevents an endless boost on a borderline pseudo-cascade.
    """
    global _aggression_until, _profile, _aggression_started_at, _aggression_blocked_until
    with _lock:
        now = time.time()
        if now >= _aggression_until:
            # Previous run has fully lapsed → potential start of a new run.
            if now < _aggression_blocked_until:
                return  # still in the post-cap cooldown — stay de-escalated
            _aggression_started_at = now
        elif now - _aggression_started_at >= _AGGRESSION_MAX_TOTAL_SEC:
            # Active run hit its ceiling — stop extending and arm the cooldown so the next
            # run can't start until COOLDOWN past when this window finally lapses.
            _aggression_blocked_until = _aggression_until + _AGGRESSION_COOLDOWN_SEC
            return
        _aggression_until = now + duration_sec
        if profile is not None:
            _profile = profile
        else:
            _profile = AggressionProfile(min_profit=min_profit)
    try:
        from cache.boundary_stats import bump as _bstats_bump
        _bstats_bump("aggression_write")
    except Exception:
        pass


def get_profile() -> AggressionProfile:
    """Returns current aggression profile, or default if not aggressive."""
    with _lock:
        if time.time() < _aggression_until:
            return _profile
    return _DEFAULT_PROFILE


def get_min_profit() -> float:
    """Returns overridden min_profit if aggressive, else 0.0 (= use config default).

    Backward-compatible convenience wrapper around get_profile().
    """
    p = get_profile()
    return p.min_profit


def is_aggressive() -> bool:
    """Check if aggression mode is currently active."""
    return time.time() < _aggression_until
