import heapq
import threading

_lock = threading.Lock()

# asset → {borrower: liq_price}  — source of truth
_liq_map: dict[str, dict[str, float]] = {}

# asset → heap[(liq_price, borrower)]  — rebuilt lazily
_liq_heap: dict[str, list] = {}
_heap_dirty: dict[str, bool] = {}


def add_position(asset: str, borrower: str, position):
    """
    Add or update borrower in the liquidation index for an asset.
    Handles duplicate entries by tracking the canonical liq_price per borrower.
    """
    with _lock:
        if asset not in _liq_map:
            _liq_map[asset]    = {}
            _liq_heap[asset]   = []
            _heap_dirty[asset] = False

        _liq_map[asset][borrower]  = position.liq_price
        _heap_dirty[asset]         = True


def _rebuild_heap(asset: str):
    """Rebuild heap from the canonical liq_map — eliminates duplicates.
    MUST be called with _lock held."""
    # Negate liq_price to simulate a max-heap: positions with the HIGHEST
    # liq_price are returned first because those are closest to current price
    # (i.e., nearest to liquidation). A min-heap on -liq_price achieves this.
    _liq_heap[asset] = [
        (-liq_price, borrower)
        for borrower, liq_price in _liq_map[asset].items()
    ]
    heapq.heapify(_liq_heap[asset])
    _heap_dirty[asset] = False


# FIX-4.3 (C8): зомби-порог. Позиции с ratio = ref_price/liq_price < 0.97 — глубоко
# подводные (давно ликвидируемые, обычно заблокированы/пустые) — уходят в хвост
# ранжирования, чтобы не вытеснять boundary-позиции (0.998–1.0) из слотов кандидатов.
_ZOMBIE_RATIO = 0.97


def get_nearest(asset: str, limit: int = 20, ref_price: float | None = None) -> list[str]:
    """
    Return up to `limit` borrowers with the highest liq_price (closest to
    current price = nearest to liquidation). Rebuilds heap if dirty.

    Uses heapq.nsmallest on the negated-liq_price heap to extract the true
    top-N by liq_price (previously used heap[:limit] which returns elements
    in heap-array order, not sorted order — incorrect for N > 1).
    When limit >= pool size, returns all borrowers without sorting overhead.

    FIX-4.3 (C8): with ref_price (current asset price) ranking switches to
    urgency = abs(ratio - 0.999) where ratio = ref_price/liq_price. Boundary
    positions (ratio 0.998–1.0, freshly liquidatable) rank first; deep-underwater
    zombies (ratio < _ZOMBIE_RATIO) and liq_price<=0 go to the tail. The old
    liq_price-DESC order ranked zombies (highest liq_price) first → with a
    candidates cap the best fires never reached the gate chain.
    NOTE: ref_price ordering is NOT liq_price-DESC — callers must not use
    DESC-based break conditions on the result.
    """
    with _lock:
        if asset not in _liq_map or not _liq_map[asset]:
            return []

        if ref_price is not None and ref_price > 0:
            def _urgency(item):
                _b, _liq = item
                if _liq <= 0:
                    return (1, 99.0)
                _ratio = ref_price / _liq
                return (1 if _ratio < _ZOMBIE_RATIO else 0, abs(_ratio - 0.999))
            ranked = sorted(_liq_map[asset].items(), key=_urgency)
            return [b for b, _ in ranked[:limit]]

        if _heap_dirty.get(asset, True):
            _rebuild_heap(asset)

        heap = _liq_heap[asset]
        n    = len(heap)

        if limit >= n:
            # Sort required: sniper_loop break-condition assumes liq_price DESC order.
            # heap-array order is NOT sorted (only heap[0] is guaranteed max).
            # heap elements: (-liq_price, borrower) → sorted ascending = liq_price descending.
            return [borrower for _, borrower in sorted(heap)]

        # heapq.nsmallest on negated liq_price → positions with highest liq_price first
        return [borrower for _, borrower in heapq.nsmallest(limit, heap)]


def remove_position(asset: str, borrower: str):
    """Remove borrower from the index (e.g., after successful liquidation)."""
    with _lock:
        if asset in _liq_map:
            _liq_map[asset].pop(borrower, None)
            _heap_dirty[asset] = True


def get_orphaned_borrowers(wl_snapshot: dict) -> dict[str, list[str]]:
    """
    Return borrowers present in liquidation_index but absent from watchlist_by_asset.
    These are 'orphaned' (zombie) entries: in the heap index but evicted from watchlist
    without cleaning the index (e.g. liquidated by competitor, or HF recovered above
    HF_WATCHLIST_THRESHOLD but remove_position was not called).

    wl_snapshot: {asset: {borrower: Position}} from watchlist_cache.snapshot().
    Returns:     {asset: [borrower, ...]} — only assets with at least one orphan.
    """
    result: dict[str, list[str]] = {}
    with _lock:
        for asset, borrowers in _liq_map.items():
            wl_asset = wl_snapshot.get(asset, {})
            orphans = [b for b in borrowers if b not in wl_asset]
            if orphans:
                result[asset] = orphans
    return result
