"""
Trigger Cache — Stage 6C: Deterministic Price Trigger Engine.

Tracks last seen price per (asset, borrower) to detect CROSS_DOWN events:
  last_price > liq_price  AND  current_price <= liq_price  → CROSS_DOWN

This prevents lossy price triggers where a brief dip below liq_price
recovers before hf_worker processes the event from the queue.

Usage:
    from cache.trigger_cache import detect_cross, update_price

    crossed = detect_cross(asset, borrower, current_price, liq_price)
    # True → force into candidates even if HF > HF_ATTACK_WINDOW
"""

import threading
import time
from typing import Optional

_lock = threading.Lock()

# (asset, borrower, direction) → {"last_price": float, "last_ts": float, "crosses": int}
_state: dict[tuple, dict] = {}

# Last 50 trigger events for /triggers command
_cross_log: list[dict] = []
_MAX_LOG = 50


def detect_cross(
    asset: str,
    borrower: str,
    current_price: float,
    liq_price: float,
    direction: str = "down",
    trigger: str | None = None,
    metadata: dict | None = None,
) -> bool:
    """
    Returns True if price just crossed through liq_price in the requested direction.
    Updates last_price regardless.

    direction="down":
      - last_price > liq_price
      - current_price <= liq_price

    direction="up":
      - last_price < liq_price
      - current_price >= liq_price
    """
    direction = (direction or "down").lower()
    if direction not in {"down", "up"}:
        raise ValueError(f"unsupported trigger direction: {direction}")

    key = (asset, borrower, direction)
    with _lock:
        state = _state.get(key)
        last_price = state["last_price"] if state else None

        # Update state
        if key not in _state:
            _state[key] = {"last_price": current_price, "last_ts": time.time(), "crosses": 0}
        else:
            _state[key]["last_price"] = current_price
            _state[key]["last_ts"]    = time.time()

        # Detect crossing
        crossed = False
        if direction == "down":
            crossed = last_price is not None and last_price > liq_price and current_price <= liq_price
        else:
            crossed = last_price is not None and last_price < liq_price and current_price >= liq_price

        if crossed:
            _state[key]["crosses"] += 1
            _record_cross(
                asset,
                borrower,
                last_price,
                current_price,
                liq_price,
                direction=direction,
                trigger=trigger or ("CROSS_DOWN" if direction == "down" else "CROSS_UP"),
                metadata=metadata,
            )
            return True

    return False


def _record_cross(
    asset: str,
    borrower: str,
    from_price: float,
    to_price: float,
    liq_price: float,
    direction: str,
    trigger: str,
    metadata: dict | None = None,
):
    """Record a trigger event for Telegram /triggers command. Must be called under _lock."""
    entry = {
        "asset":      asset,
        "borrower":   borrower,
        "from_price": from_price,
        "to_price":   to_price,
        "liq_price":  liq_price,
        "ts":         time.time(),
        "direction":  direction,
        "trigger":    trigger,
    }
    if metadata:
        entry.update(metadata)
    _cross_log.append(entry)
    if len(_cross_log) > _MAX_LOG:
        _cross_log.pop(0)
    print(
        f"[TRIGGER] {asset} {trigger} {borrower[:10]}... "
        f"${from_price:,.2f} → ${to_price:,.2f} "
        f"(liq=${liq_price:,.2f})"
    )


def get_recent_crosses(n: int = 10) -> list[dict]:
    """Return the last n trigger events."""
    with _lock:
        return list(_cross_log[-n:])


def clear_borrower(asset: str, borrower: str) -> None:
    """Remove tracking state for a borrower (e.g. after liquidation)."""
    with _lock:
        _state.pop((asset, borrower, "down"), None)
        _state.pop((asset, borrower, "up"), None)
