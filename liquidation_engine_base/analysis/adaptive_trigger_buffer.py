"""
Adaptive Trigger Buffer — auto-calibrates PREDICTIVE_TRIGGER_BUFFER based on
win/loss forensics data.

Runs periodically (every 30 minutes), reads execution_attempts from DB,
and adjusts the buffer:
  - High revert rate (>50%) → increase buffer (fire later, fewer reverts)
  - Low win rate (<30%) + low revert rate (<10%) → decrease buffer (fire earlier)
  - Otherwise → keep current buffer

Buffer is clamped to [0.0005, 0.003] (0.05% — 0.3%).

The adjusted buffer is stored in config.PREDICTIVE_TRIGGER_BUFFER so that
position_breakdown_worker picks it up on the next pre-compute cycle.

Requires ШАГ 7 (loss forensics) data — at least 50 data points to activate.
Until then, uses the static default from config.

ATB-B3: buffer is persisted to DB (scanner_state key "adaptive_trigger_buffer")
and restored on startup so calibration survives restarts.

ATB-B1: _MIN_DATA_POINTS check uses total_attempts (success + final revert only),
not total (which includes broadcast_fail / timeout "noise").

ATB-B2: revert_retry not counted in reverts — only final revert status is used,
preventing double-counting of retry intermediate statuses.
"""

import time
import threading

import config
import db.database as db

_write_lock = threading.Lock()  # guards config.PREDICTIVE_TRIGGER_BUFFER writes (write side only — reads are atomic via GIL)

_MIN_BUFFER = 0.0005   # 0.05%
_MAX_BUFFER = 0.003    # 0.3%
_MIN_DATA_POINTS = 50  # minimum *meaningful* attempts (success + final revert) before adaptive kicks in
_RECALC_INTERVAL = 1800  # 30 minutes
_WARM_UP_DELAY = 300     # ATB-B5: 5 min warm-up on first start before first calibration
_DB_KEY = "adaptive_trigger_buffer"


def _persist_buffer(value: float) -> None:
    """ATB-B3: Save current buffer to DB so it survives restarts."""
    try:
        db.set_scanner_state(_DB_KEY, value)
    except Exception:
        pass


def _load_persisted_buffer() -> float | None:
    """ATB-B3: Load previously saved buffer from DB."""
    try:
        raw = db.get_scanner_state(_DB_KEY)
        if raw is not None:
            val = float(raw)
            if _MIN_BUFFER <= val <= _MAX_BUFFER:
                return val
    except Exception:
        pass
    return None


def _recalculate() -> float | None:
    """Recalculate buffer based on last 24h of forensics data.

    Returns new buffer value, or None if not enough data or no meaningful change.
    """
    try:
        summary = db.get_forensics_summary(hours=24)
    except Exception:
        return None

    by_status = summary.get("by_status", {})
    successes = by_status.get("success", 0)
    # ATB-B2: only final revert status — revert_retry is an intermediate state
    # (one failed TX with 2 retries writes 2×revert_retry + 1×revert; counting
    # revert_retry would count that TX as 3 reverts instead of 1, inflating revert_rate).
    reverts = by_status.get("revert", 0)
    total_attempts = successes + reverts

    # ATB-B1: use total_attempts (meaningful executions) for the threshold, not total
    # (which includes broadcast_fail and timeout "noise" that skew the count).
    if total_attempts < _MIN_DATA_POINTS:
        return None

    revert_rate = reverts / total_attempts
    win_rate = successes / total_attempts

    current = getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)

    if revert_rate > 0.5:
        # Too many reverts — firing too early, increase buffer
        new_buffer = current * 1.2
    elif win_rate < 0.3 and revert_rate < 0.1:
        # Low win rate but not reverting — we're too late, decrease buffer.
        # NOTE (ATB-B4): this condition cannot distinguish "fired too late" from
        # "lost to faster competitors". Treat as directional signal, not certainty.
        new_buffer = current * 0.8
    else:
        # Stable — keep current
        return None

    new_buffer = max(_MIN_BUFFER, min(_MAX_BUFFER, new_buffer))

    # Only update if meaningful change (>5%)
    if abs(new_buffer - current) / current < 0.05:
        return None

    return new_buffer


def adaptive_trigger_buffer_loop():
    """Runs as a daemon thread. Recalculates trigger buffer every 30 minutes."""
    # ATB-B3: restore persisted buffer from previous run on startup
    saved = _load_persisted_buffer()
    if saved is not None:
        with _write_lock:
            config.PREDICTIVE_TRIGGER_BUFFER = saved
        print(f"[ADAPTIVE_TRIGGER] restored buffer from DB: {saved:.4f}")
    else:
        print(f"[ADAPTIVE_TRIGGER] no persisted buffer — using config default: {getattr(config, 'PREDICTIVE_TRIGGER_BUFFER', 0.001):.4f}")

    print(f"[ADAPTIVE_TRIGGER] started — warm-up {_WARM_UP_DELAY}s then recalc every 30m (needs {_MIN_DATA_POINTS}+ executions)")

    # ATB-B5: short warm-up delay (5 min) instead of full 30 min for first calibration
    time.sleep(_WARM_UP_DELAY)

    while True:
        try:
            new_buffer = _recalculate()
            if new_buffer is not None:
                old = getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)
                with _write_lock:
                    config.PREDICTIVE_TRIGGER_BUFFER = new_buffer
                _persist_buffer(new_buffer)   # ATB-B3: persist so it survives restart
                print(
                    f"[ADAPTIVE_TRIGGER] buffer adjusted: "
                    f"{old:.4f} → {new_buffer:.4f} ({(new_buffer/old - 1)*100:+.1f}%)"
                )
        except Exception as e:
            print(f"[ADAPTIVE_TRIGGER] error: {e}")

        time.sleep(_RECALC_INTERVAL)
