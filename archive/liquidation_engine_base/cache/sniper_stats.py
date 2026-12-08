"""
Sniper Stats — per-asset win/loss tracking for adaptive trigger multiplier.

Plan 11 ШАГ 5: instead of a single global PREDICTIVE_TRIGGER_BUFFER, adjust
behavior per-asset based on recent outcomes.

Logic:
  - High revert rate (>50%) → be more conservative (narrower trigger) = 0.7×
  - Low win rate (<20%) + low revert → losing to competitors → wider trigger = 1.3×
  - High win rate (>50%) → slightly conservative to save gas = 0.9×
  - Default → 1.0×

Plan 13 ШАГ 3: Reactive streak — last 5 outcomes tracked per asset.
  - 3 consecutive losses → immediate trigger_mul × 1.2 boost
  - 3 consecutive wins  → immediate trigger_mul × 0.9
  - Capped to [0.7, 1.5] range to prevent overreaction.

Stats decay every hour to prevent stale patterns from dominating.

Thread-safe: sniper_loop writes (record_fire), receipt_collector writes
(record_outcome), sniper_loop reads (get_trigger_multiplier, get_win_rate).
"""

import threading
import time


_lock = threading.Lock()
_DECAY_INTERVAL = 3600.0  # reset counters every hour
_STREAK_SIZE = 5           # track last N outcomes for reactive adaptation


class _AssetStats:
    __slots__ = ("fired", "success", "revert", "competitor_won", "last_reset",
                 "recent_outcomes")

    def __init__(self) -> None:
        self.fired: int = 0
        self.success: int = 0
        self.revert: int = 0
        self.competitor_won: int = 0
        self.last_reset: float = time.time()
        self.recent_outcomes: list[bool] = []  # True=success, False=loss


_stats: dict[str, _AssetStats] = {}

# ── Per-trigger-reason counters ───────────────────────────────────────────────
# Tracks fired/success/revert per signal quality class.
# Answers: "is cache_drift generating revert rate different from standard?"
_reason_lock = threading.Lock()
_reason_stats: dict[str, dict[str, int]] = {}   # reason → {fired, success, revert}


def record_fire_reason(reason: str) -> None:
    """Record a fired TX by trigger reason."""
    with _reason_lock:
        if reason not in _reason_stats:
            _reason_stats[reason] = {"fired": 0, "success": 0, "revert": 0}
        _reason_stats[reason]["fired"] += 1


def record_outcome_reason(reason: str, outcome: str) -> None:
    """Record outcome (success/revert) per trigger reason."""
    with _reason_lock:
        if reason not in _reason_stats:
            _reason_stats[reason] = {"fired": 0, "success": 0, "revert": 0}
        if outcome == "success":
            _reason_stats[reason]["success"] += 1
        elif outcome in ("revert", "revert_retry"):
            _reason_stats[reason]["revert"] += 1


# ── BUG-PRE-6: per-asset pre-event telemetry ─────────────────────────────────
# Counters for preconf-feed-triggered fires (pre-event detection path; the signal now
# comes from services/flashblocks_feed.py, not the retired Arbitrum sequencer feed).
# Answers: "is pre-event path actually working per-asset, and at what revert rate?"
_pre_event_lock = threading.Lock()
_pre_event_stats: dict[str, dict[str, int]] = {}   # asset → {signals, fires, wins, reverts}


def _pe_init(asset: str) -> dict[str, int]:
    if asset not in _pre_event_stats:
        _pre_event_stats[asset] = {"signals": 0, "fires": 0, "wins": 0, "reverts": 0}
    return _pre_event_stats[asset]


def record_pre_event_signal(asset: str) -> None:
    """Preconf feed saw an oracle update for `asset` (is_oracle_pending=True)."""
    with _pre_event_lock:
        _pe_init(asset)["signals"] += 1


def record_pre_event_fire(asset: str) -> None:
    """sniper_loop fired tx via pre-event fast path for `asset`."""
    with _pre_event_lock:
        _pe_init(asset)["fires"] += 1


def record_pre_event_outcome(asset: str, success: bool) -> None:
    """Receipt classifier reports outcome for a pre-event fire."""
    with _pre_event_lock:
        d = _pe_init(asset)
        if success:
            d["wins"] += 1
        else:
            d["reverts"] += 1


def get_pre_event_stats() -> dict[str, dict]:
    """Snapshot pre-event stats for TG/monitoring. Includes revert_rate."""
    with _pre_event_lock:
        out = {}
        for asset, v in _pre_event_stats.items():
            fires = v["fires"]
            wins = v["wins"]
            reverts = v["reverts"]
            out[asset] = {
                **v,
                "fire_rate":   f"{fires/v['signals']:.0%}" if v["signals"] else "N/A",
                "revert_rate": f"{reverts/fires:.0%}" if fires else "N/A",
                "win_rate":    f"{wins/fires:.0%}" if fires else "N/A",
            }
        return out


# Tx-hash registry: links a fired pre-event TX to its asset so receipt_collector can
# record the outcome against the right per-asset counter even though it doesn't know
# whether the fire was pre-event.
_pre_event_pending: dict[str, str] = {}   # tx_hash → asset
_pre_event_pending_lock = threading.Lock()


def mark_pre_event_pending(tx_hash: str, asset: str) -> None:
    """Mark a tx_hash as fired via pre-event path. Called by sniper_loop after fire."""
    with _pre_event_pending_lock:
        _pre_event_pending[tx_hash.lower()] = asset


def pop_pre_event(tx_hash: str) -> str | None:
    """Return asset name if tx_hash was pre-event fire, else None. Pops the entry."""
    with _pre_event_pending_lock:
        return _pre_event_pending.pop(tx_hash.lower(), None)


def get_pre_event_revert_rate(asset: str, min_fires: int = 5) -> float | None:
    """Return revert rate for `asset` pre-event fires, or None if not enough data.

    Used by BUG-PRE-7 kill-switch — auto-disable pre-event path if rate > 20%.
    """
    with _pre_event_lock:
        v = _pre_event_stats.get(asset)
        if not v or v["fires"] < min_fires:
            return None
        return v["reverts"] / v["fires"] if v["fires"] else 0.0


def get_reason_stats() -> dict:
    """Return per-reason stats snapshot for TG/monitoring."""
    with _reason_lock:
        return {
            r: {
                **v,
                "revert_rate": f"{v['revert']/v['fired']:.0%}" if v["fired"] else "N/A",
                "win_rate":    f"{v['success']/v['fired']:.0%}" if v["fired"] else "N/A",
            }
            for r, v in _reason_stats.items()
        }


def record_fire(asset: str) -> None:
    """Record that sniper fired a tx for this asset."""
    with _lock:
        s = _stats.get(asset)
        if s is None:
            s = _AssetStats()
            _stats[asset] = s
        s.fired += 1


def record_outcome(asset: str, outcome: str) -> None:
    """Record outcome for this asset.

    outcome: 'success', 'revert', 'revert_retry', 'competitor_won',
             'timeout', 'broadcast_fail'
    """
    with _lock:
        s = _stats.get(asset)
        if s is None:
            s = _AssetStats()
            _stats[asset] = s
        if outcome == "success":
            s.success += 1
            s.recent_outcomes.append(True)
        elif outcome in ("revert", "revert_retry"):
            s.revert += 1
            s.recent_outcomes.append(False)
        elif outcome == "competitor_won":
            s.competitor_won += 1
            s.recent_outcomes.append(False)
        else:
            # timeout, broadcast_fail — count as loss for streak
            s.recent_outcomes.append(False)
        # Keep only last N outcomes
        if len(s.recent_outcomes) > _STREAK_SIZE:
            s.recent_outcomes = s.recent_outcomes[-_STREAK_SIZE:]


def get_trigger_multiplier(asset: str) -> float:
    """Returns trigger buffer multiplier based on recent performance.

    > 1.0 = more aggressive (wider trigger, fire earlier)
    < 1.0 = more conservative (narrower trigger, fire later)
    = 1.0 = no adjustment

    Plan 13: reactive streak applied on top of base multiplier.
    """
    with _lock:
        s = _stats.get(asset)
        if s is None or s.fired < 3:
            return 1.0
        # Decay old stats
        if time.time() - s.last_reset > _DECAY_INTERVAL:
            _stats[asset] = _AssetStats()
            return 1.0
        fired = s.fired
        success = s.success
        revert = s.revert
        recent = list(s.recent_outcomes)

    if fired == 0:
        return 1.0

    win_rate = success / fired
    revert_rate = revert / fired

    # Base multiplier (Plan 11 logic)
    if revert_rate > 0.5:
        base_mul = 0.7   # too many reverts → trigger too early → be conservative
    elif win_rate < 0.2 and revert_rate < 0.2:
        base_mul = 1.3   # losing to competitors, not reverting → fire earlier
    elif win_rate > 0.5:
        base_mul = 0.9   # winning well → slight conservatism saves gas
    else:
        base_mul = 1.0

    # Plan 13 ШАГ 3: Reactive streak override
    if len(recent) >= 3:
        last3 = recent[-3:]
        if not any(last3):
            # 3 consecutive losses → immediate boost (fire earlier)
            base_mul = min(base_mul * 1.2, 1.5)
        elif all(last3):
            # 3 consecutive wins → slight conservatism
            base_mul = max(base_mul * 0.9, 0.7)

    return base_mul


def get_win_rate(asset: str) -> float:
    """Returns raw win rate (0.0-1.0), or 0.5 (neutral) if not enough data.

    Plan 13 ШАГ 2: used by sniper_loop for P(win) scoring multiplier.
    """
    with _lock:
        s = _stats.get(asset)
        if s is None or s.fired < 3:
            return 0.5  # no data — neutral
        if time.time() - s.last_reset > _DECAY_INTERVAL:
            return 0.5
        fired = s.fired
        success = s.success

    return success / fired if fired > 0 else 0.5


def get_stats_snapshot() -> dict[str, dict]:
    """Return stats for TG/monitoring. Non-blocking copy."""
    with _lock:
        result = {}
        now = time.time()
        for asset, s in _stats.items():
            if s.fired == 0:
                continue
            # Compute trigger_mul inline — avoids re-acquiring _lock (deadlock fix)
            if s.fired >= 3 and now - s.last_reset <= _DECAY_INTERVAL:
                _wr = s.success / s.fired
                _rr = s.revert / s.fired
                if _rr > 0.5:
                    _mul = 0.7
                elif _wr < 0.2 and _rr < 0.2:
                    _mul = 1.3
                elif _wr > 0.5:
                    _mul = 0.9
                else:
                    _mul = 1.0
                if len(s.recent_outcomes) >= 3:
                    last3 = s.recent_outcomes[-3:]
                    if not any(last3):
                        _mul = min(_mul * 1.2, 1.5)
                    elif all(last3):
                        _mul = max(_mul * 0.9, 0.7)
            else:
                _mul = 1.0
            result[asset] = {
                "fired": s.fired,
                "success": s.success,
                "revert": s.revert,
                "competitor_won": s.competitor_won,
                "win_rate": f"{s.success / s.fired:.0%}" if s.fired > 0 else "N/A",
                "trigger_mul": _mul,
                "streak": "".join("W" if o else "L" for o in s.recent_outcomes),
            }
        return result
