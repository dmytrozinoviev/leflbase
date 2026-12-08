"""
TTL Cache — rolling price history per asset для расчёта velocity и ETA.

Единственный writer: price_worker (append через update_price_history).
Множество readers: decision_worker (get_price_history).
Python GIL гарантирует атомарность deque.append / list(deque).
"""

from collections import deque

# Maximum number of price events to keep per asset.
# Chainlink WETH/USD обновляется ~каждые 60s → 20 событий ≈ ~20 минут истории.
MAX_HISTORY = 20

# price: float, timestamp: float (unix seconds)
_price_history: dict[str, deque] = {}


def update_price_history(asset: str, price: float, timestamp: float | None = None):
    """Append (price, timestamp) to asset's rolling history. Called from price_worker."""
    import time
    if asset not in _price_history:
        _price_history[asset] = deque(maxlen=MAX_HISTORY)
    _price_history[asset].append((price, timestamp if timestamp is not None else time.time()))


def get_price_history(asset: str) -> list[tuple[float, float]]:
    """Return list of (price, timestamp) tuples, oldest first. Empty if no data."""
    dq = _price_history.get(asset)
    if not dq:
        return []
    return list(dq)
