"""
HF Cross Cache — Stage 9: HF Cross Liquidation Engine.

Stores previous HF per borrower to detect HF crossings (prev_hf >= 1 → hf < 1).
Tracks cooldown to prevent duplicate events within HF_CROSS_COOLDOWN seconds.
Keeps last 10 crossing events for /hf_cross Telegram command.

O(1) per borrower. Memory: ~10k borrowers < 1 MB.
"""

import threading
import time
from collections import deque


_lock = threading.Lock()

# borrower → previous computed HF
_hf_prev: dict[str, float] = {}

# borrower → timestamp of last HF_CROSS event (for cooldown)
_last_cross_ts: dict[str, float] = {}

# Last 10 crossing events (for /hf_cross TG command)
_cross_history: deque = deque(maxlen=10)


def get_prev_hf(borrower: str) -> float | None:
    """Return previous HF for borrower, or None if not yet tracked."""
    return _hf_prev.get(borrower)


def update_hf(borrower: str, hf: float) -> None:
    """Update stored HF for borrower."""
    with _lock:
        _hf_prev[borrower] = hf


def clear_borrower(borrower: str) -> None:
    """Remove borrower from all tracking maps."""
    with _lock:
        _hf_prev.pop(borrower, None)
        _last_cross_ts.pop(borrower, None)


def is_cooldown_active(borrower: str) -> bool:
    """Return True if borrower is within HF_CROSS_COOLDOWN window since last event."""
    from config import HF_CROSS_COOLDOWN
    last = _last_cross_ts.get(borrower, 0.0)
    return (time.time() - last) < HF_CROSS_COOLDOWN


def record_crossing(
    borrower: str,
    asset: str,
    hf: float,
    prev_hf: float,
    liq_price: float,
    price: float,
    trigger: str = "collateral_side",
    debt_symbol: str = "",
    debt_liq_price: float = 0.0,
    debt_price: float = 0.0,
) -> None:
    """Record a detected crossing event (updates cooldown + history)."""
    now = time.time()
    with _lock:
        _last_cross_ts[borrower] = now
        _cross_history.append({
            "borrower":  borrower,
            "asset":     asset,
            "hf":        hf,
            "prev_hf":   prev_hf,
            "liq_price": liq_price,
            "price":     price,
            "ts":        now,
            "trigger":   trigger,
            "debt_symbol": debt_symbol,
            "debt_liq_price": debt_liq_price,
            "debt_price": debt_price,
        })


def get_recent_crossings(n: int = 10) -> list:
    """Return last n crossing events (most recent last)."""
    with _lock:
        items = list(_cross_history)
    return items[-n:]
