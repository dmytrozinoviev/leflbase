"""
HF Transition Detector — Stage 14 (Aave State Transition Engine).

Tracks Health Factor history per borrower and computes HF velocity (rate of change).
Used to predict imminent liquidations due to:
  - Interest accrual (debt grows over time → HF drifts down without price change)
  - Partial repayments / supply changes
  - Oracle vs actual Aave state desynchronization

Key concept:
  HF velocity = ΔHF / Δtime  (fractional change per second)
  Negative velocity = HF declining → approaching liquidation

Classification:
  velocity < HF_VELOCITY_IMMINENT (-0.01) → imminent
  velocity < HF_VELOCITY_WARNING  (-0.005) → warning
  velocity >= 0 → safe (recovering)

Integration:
  - hf_worker calls record_hf() on each HF computation
  - decision_worker reads get_velocity_score_boost() to prioritize fast-declining positions
  - TG /hf_trend shows top borrowers by velocity
"""

import threading
import time
from collections import deque

from config import HF_HISTORY_MAXLEN, HF_VELOCITY_IMMINENT, HF_VELOCITY_WARNING


_lock = threading.Lock()
# borrower → deque of (unix_timestamp, hf_value)
_hf_history: dict[str, deque] = {}

# Minimum data points required for velocity computation
_HF_MIN_POINTS = 2


def record_hf(borrower: str, hf: float) -> None:
    """Record a new HF reading for a borrower."""
    if hf <= 0:
        return
    with _lock:
        if borrower not in _hf_history:
            _hf_history[borrower] = deque(maxlen=HF_HISTORY_MAXLEN)
        _hf_history[borrower].append((time.time(), hf))


def get_hf_velocity(borrower: str) -> float | None:
    """
    Compute HF velocity (ΔHF/sec) using simple linear regression on recent history.

    Returns None if fewer than 2 data points.
    Negative = HF declining (approaching liquidation).
    """
    with _lock:
        hist = list(_hf_history.get(borrower, []))

    if len(hist) < _HF_MIN_POINTS:
        return None

    n = len(hist)
    times = [p[0] for p in hist]
    hfs   = [p[1] for p in hist]

    t_bar = sum(times) / n
    h_bar = sum(hfs) / n

    num = sum((t - t_bar) * (h - h_bar) for t, h in zip(times, hfs))
    den = sum((t - t_bar) ** 2 for t in times)

    if den == 0:
        return None

    return num / den  # ΔHF / second


def classify_velocity(velocity: float | None) -> str:
    """Returns 'imminent', 'warning', 'safe', or 'unknown'."""
    if velocity is None:
        return "unknown"
    if velocity < HF_VELOCITY_IMMINENT:
        return "imminent"
    if velocity < HF_VELOCITY_WARNING:
        return "warning"
    return "safe"


def get_velocity_score_boost(borrower: str) -> float:
    """
    Score boost for decision_worker based on HF velocity.
    Imminent: +15, Warning: +7, others: 0.
    """
    velocity = get_hf_velocity(borrower)
    cls = classify_velocity(velocity)
    if cls == "imminent":
        return 15.0
    if cls == "warning":
        return 7.0
    return 0.0


def get_top_by_velocity(n: int = 10) -> list[dict]:
    """Returns top N borrowers sorted by most-negative HF velocity."""
    with _lock:
        borrowers = list(_hf_history.keys())

    results = []
    for b in borrowers:
        velocity = get_hf_velocity(b)
        if velocity is not None:
            with _lock:
                hist = list(_hf_history.get(b, []))
            latest_hf   = hist[-1][1] if hist else None
            first_ts    = hist[0][0]  if hist else time.time()
            data_points = len(hist)
            results.append({
                "borrower":       b,
                "velocity":       velocity,
                "classification": classify_velocity(velocity),
                "latest_hf":      latest_hf,
                "data_points":    data_points,
                "age_sec":        time.time() - first_ts,
            })

    results.sort(key=lambda x: x["velocity"])  # most negative first
    return results[:n]


def remove_borrower(borrower: str) -> None:
    """Remove a borrower from tracking (liquidated or fully repaid)."""
    with _lock:
        _hf_history.pop(borrower, None)


def get_stats() -> dict:
    """Summary stats for monitoring / TG /hf_trend."""
    with _lock:
        total     = len(_hf_history)
        borrowers = list(_hf_history.keys())

    if not total:
        return {"total": 0, "imminent": 0, "warning": 0, "safe": 0, "unknown": 0}

    counts: dict[str, int] = {"imminent": 0, "warning": 0, "safe": 0, "unknown": 0}
    for b in borrowers:
        cls = classify_velocity(get_hf_velocity(b))
        counts[cls] = counts.get(cls, 0) + 1

    return {"total": total, **counts}
