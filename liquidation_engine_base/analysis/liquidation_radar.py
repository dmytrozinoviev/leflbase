"""
Liquidation Radar — cluster map for watchlist positions.

Groups watchlist positions by liq_price bucket (magnitude-appropriate step).
Used by:
  - radar_worker  : detects cluster entries + approaching clusters on price ticks
  - tg/bot.py     : /radar command shows upcoming liquidation clusters
"""

import math

from cache.watchlist_cache import get_positions, get_positions_by_debt


def _price_bucket(liq_price: float) -> float:
    """Floor liq_price to nearest magnitude-appropriate step.

    Uses math.floor (not round) so bucket is always <= liq_price —
    prevents a position with liq_price < current_price from being
    shown in a bucket > current_price due to rounding.
    """
    if liq_price < 0.01:
        step = 0.001
    elif liq_price < 0.10:
        step = 0.005
    elif liq_price < 1.0:
        step = 0.01
    elif liq_price < 10:
        step = 0.1
    elif liq_price < 100:
        step = 1.0
    elif liq_price < 1_000:
        step = 10.0
    elif liq_price < 10_000:
        step = 50.0   # was 100 — prevented banker's rounding artefact ($1,950 → $2,000)
    else:
        step = 500.0
    return math.floor(liq_price / step) * step


def get_cluster_map(asset: str, current_price: float) -> list[tuple[float, list[str]]]:
    """
    Return upcoming clusters (positions not yet liquidatable) sorted nearest-first.
    Includes all buckets (even size-1) for full /radar visibility.

    Returns [(bucket_price, [borrowers, ...]), ...]  sorted by bucket_price DESC (nearest first).
    """
    positions = get_positions(asset)  # thread-safe copy
    buckets: dict[float, list[str]] = {}

    for borrower, pos in positions.items():
        if pos.liq_price <= 0 or pos.liq_price >= current_price:
            continue  # already liquidatable or no liq_price
        bucket = _price_bucket(pos.liq_price)
        buckets.setdefault(bucket, []).append(borrower)

    result = list(buckets.items())
    result.sort(key=lambda x: x[0], reverse=True)
    return result


def get_liquidatable_now(asset: str, current_price: float) -> list[str]:
    """Return borrowers whose cached liq_price > current_price (liquidatable now)."""
    positions = get_positions(asset)  # thread-safe copy
    return [
        borrower for borrower, pos in positions.items()
        if pos.liq_price > 0 and pos.liq_price > current_price
    ]


def get_debt_cluster_map(debt_symbol: str, current_price: float) -> list[tuple[float, list[str]]]:
    """
    Return upcoming debt-side clusters sorted nearest-first.

    Debt-side positions become liquidatable when current_debt_price rises ABOVE
    debt_liq_price. Therefore upcoming buckets live above the current price.
    """
    positions = get_positions_by_debt(debt_symbol)
    buckets: dict[float, list[str]] = {}

    for borrower, pos in positions.items():
        if pos.debt_liq_price <= 0 or pos.debt_liq_price <= current_price:
            continue
        bucket = _price_bucket(pos.debt_liq_price)
        buckets.setdefault(bucket, []).append(borrower)

    result = list(buckets.items())
    result.sort(key=lambda x: x[0])
    return result


def get_cluster_map_precise(asset: str, current_price: float) -> list[tuple[float, list[str]]]:
    """
    Return upcoming clusters using 0.5%-wide price buckets for precise /radar display.
    Unlike get_cluster_map (magnitude-based steps), buckets here are always current_price×0.5%,
    giving labels like $1,952.11 instead of the coarse $1,950.00.

    Returns [(bucket_price, [borrowers, ...]), ...] sorted nearest-first (DESC).
    """
    if current_price <= 0:
        return []
    positions = get_positions(asset)
    buckets: dict[float, list[str]] = {}
    bucket_step = current_price * 0.005

    for borrower, pos in positions.items():
        if pos.liq_price <= 0 or pos.liq_price >= current_price:
            continue
        bucket = math.floor(pos.liq_price / bucket_step) * bucket_step
        buckets.setdefault(bucket, []).append(borrower)

    result = list(buckets.items())
    result.sort(key=lambda x: x[0], reverse=True)
    return result


def get_debt_cluster_map_precise(debt_symbol: str, current_price: float) -> list[tuple[float, list[str]]]:
    """
    Return upcoming debt-side clusters using 0.5%-wide price buckets for precise /radar display.

    Returns [(bucket_price, [borrowers, ...]), ...] sorted nearest-first (ASC from current).
    """
    if current_price <= 0:
        return []
    positions = get_positions_by_debt(debt_symbol)
    buckets: dict[float, list[str]] = {}
    bucket_step = current_price * 0.005

    for borrower, pos in positions.items():
        if pos.debt_liq_price <= 0 or pos.debt_liq_price <= current_price:
            continue
        bucket = math.floor(pos.debt_liq_price / bucket_step) * bucket_step
        buckets.setdefault(bucket, []).append(borrower)

    result = list(buckets.items())
    result.sort(key=lambda x: x[0])
    return result


def get_debt_liquidatable_now(debt_symbol: str, current_price: float) -> list[str]:
    """Return borrowers liquidatable now because debt price rose above debt_liq_price."""
    positions = get_positions_by_debt(debt_symbol)
    return [
        borrower for borrower, pos in positions.items()
        if pos.debt_liq_price > 0 and current_price >= pos.debt_liq_price
    ]


def get_cluster_hits(
    asset: str,
    prev_price: float,
    current_price: float,
    min_cluster_size: int = 2,
) -> list[tuple[float, list[str]]]:
    """
    Clusters newly entered as price dropped from prev_price to current_price.
    A position is "newly entered" when: current_price < liq_price <= prev_price.

    Only returns buckets with >= min_cluster_size positions (single positions = noise).
    Sorted by bucket_price DESC (highest liq_price = deepest into the cluster first).
    """
    if current_price >= prev_price:
        return []  # price up or flat — no new hits

    positions = get_positions(asset)  # thread-safe copy
    buckets: dict[float, list[str]] = {}

    for borrower, pos in positions.items():
        if pos.liq_price <= 0:
            continue
        if current_price < pos.liq_price <= prev_price:
            bucket = _price_bucket(pos.liq_price)
            buckets.setdefault(bucket, []).append(borrower)

    result = [
        (b, bwrs) for b, bwrs in sorted(buckets.items(), reverse=True)
        if len(bwrs) >= min_cluster_size
    ]
    return result


def get_borrower_cluster_size(asset: str, borrower: str, current_price: float) -> int:
    """
    Return the number of positions (including this borrower) in the same liq_price
    bucket as `borrower`. Used by decision_worker for cluster score boost.

    Returns 0 if the borrower has no valid liq_price or is already liquidatable.
    """
    positions = get_positions(asset)  # thread-safe copy
    pos = positions.get(borrower)
    if not pos or pos.liq_price <= 0 or pos.liq_price >= current_price:
        return 0
    bucket = _price_bucket(pos.liq_price)
    return sum(
        1 for p in positions.values()
        if p.liq_price > 0 and _price_bucket(p.liq_price) == bucket
    )


def get_approaching_clusters(
    asset: str,
    current_price: float,
    pct: float = 0.02,
    min_cluster_size: int = 3,
) -> list[tuple[float, list[str]]]:
    """
    Clusters within pct% below current_price (approaching but not yet liquidatable).
    Only returns buckets with >= min_cluster_size positions.

    pct=0.02 means: if price drops 2%, these positions become liquidatable.
    """
    lower_bound = current_price * (1 - pct)
    positions   = get_positions(asset)  # thread-safe copy
    buckets: dict[float, list[str]] = {}

    for borrower, pos in positions.items():
        if pos.liq_price <= 0:
            continue
        if lower_bound <= pos.liq_price < current_price:
            bucket = _price_bucket(pos.liq_price)
            buckets.setdefault(bucket, []).append(borrower)

    result = [
        (b, bwrs) for b, bwrs in sorted(buckets.items(), reverse=True)
        if len(bwrs) >= min_cluster_size
    ]
    return result
