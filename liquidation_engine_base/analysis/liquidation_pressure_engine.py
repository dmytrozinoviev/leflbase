"""
Liquidation Pressure Engine — cascade risk detection.

Scans the watchlist and builds a pressure_map: a dictionary of
{bucket_price → total_debt_usd} for positions whose liq_price falls
within PRESSURE_DEPTH_PCT below the current price.

Key insight: if current price drops X%, positions with liq_price in
[current * (1-X), current] all become simultaneously liquidatable.
When total debt in that window exceeds CASCADE_PRESSURE_THRESHOLD,
it signals a potential cascade that warrants pre-fetching and alerting.

BUCKET_SIZE_PCT = 0.01  → 1% buckets, self-normalizing to current price
PRESSURE_DEPTH_PCT = 0.05 → scan 5% below current price
CASCADE_PRESSURE_THRESHOLD = 500_000 → $500k triggers PRESSURE_ALERT
"""

import math

from cache.watchlist_cache import get_positions, get_positions_by_debt

# Fraction of current price per bucket (1% buckets)
BUCKET_SIZE_PCT = 0.01

# Depth of the pressure window below current price (5%)
PRESSURE_DEPTH_PCT = 0.05

# Total debt threshold that triggers a PRESSURE_ALERT
CASCADE_PRESSURE_THRESHOLD = 500_000


def compute_pressure(asset: str, current_price: float) -> dict:
    """
    Compute liquidation pressure for a given asset at current_price.

    Scans watchlist positions and sums debt_usd into 1%-wide price buckets
    for all positions with liq_price in [current_price × 0.95, current_price).

    Returns:
        total_debt_usd  — total debt in the depth window
        next_level_usd  — debt in the most immediate bucket (highest bucket)
        pressure_map    — {bucket_price: debt_usd} sorted descending by price
        n_positions     — number of positions in the window
        top_borrowers   — top 5 borrowers by debt_usd (for pre-fetch)
    """
    if current_price <= 0:
        return _empty()

    positions = get_positions(asset)
    if not positions:
        return _empty()

    lower_bound = current_price * (1.0 - PRESSURE_DEPTH_PCT)
    bucket_step = current_price * BUCKET_SIZE_PCT

    pressure_map: dict[float, float] = {}
    n_map: dict[float, int] = {}            # position count per bucket
    max_single_map: dict[float, float] = {} # largest single-borrower debt per bucket
    top_candidates: list[tuple[float, str]] = []  # (debt_usd, borrower)

    for borrower, pos in positions.items():
        liq_price = pos.liq_price
        if liq_price <= 0:
            continue

        # Only positions within the depth window and not yet liquidatable
        if liq_price < lower_bound or liq_price >= current_price:
            continue

        bucket = math.floor(liq_price / bucket_step) * bucket_step
        pressure_map[bucket] = pressure_map.get(bucket, 0.0) + pos.debt_amount
        n_map[bucket] = n_map.get(bucket, 0) + 1
        if pos.debt_amount > max_single_map.get(bucket, 0.0):
            max_single_map[bucket] = pos.debt_amount
        top_candidates.append((pos.debt_amount, borrower))

    if not pressure_map:
        return _empty()

    total_debt_usd = sum(pressure_map.values())

    # Most immediate bucket = the one just below current price
    top_bucket = math.floor((current_price - 1e-9) / bucket_step) * bucket_step
    next_level_usd = pressure_map.get(top_bucket, 0.0)

    # Top borrowers by debt size (for pre-fetch to warm liq_price data)
    top_candidates.sort(key=lambda x: -x[0])
    top_borrowers = [b for _, b in top_candidates[:5]]

    return {
        "total_debt_usd":  total_debt_usd,
        "next_level_usd":  next_level_usd,
        "pressure_map":    pressure_map,
        "n_map":           n_map,
        "max_single_map":  max_single_map,
        "n_positions":     len(top_candidates),
        "top_borrowers":   top_borrowers,
    }


def compute_debt_pressure(debt_symbol: str, current_price: float) -> dict:
    """
    Compute debt-side liquidation pressure for a debt asset at current_price.

    Window scans debt_liq_price in (current_price, current_price × (1 + depth)]:
    if the debt asset rises by X%, all positions in that window become
    simultaneously liquidatable.
    """
    if current_price <= 0:
        return _empty()

    positions = get_positions_by_debt(debt_symbol)
    if not positions:
        return _empty()

    upper_bound = current_price * (1.0 + PRESSURE_DEPTH_PCT)
    bucket_step = current_price * BUCKET_SIZE_PCT

    pressure_map: dict[float, float] = {}
    n_map: dict[float, int] = {}            # position count per bucket
    max_single_map: dict[float, float] = {} # largest single-borrower debt per bucket
    top_candidates: list[tuple[float, str]] = []

    for borrower, pos in positions.items():
        liq_price = pos.debt_liq_price
        if liq_price <= 0:
            continue
        if liq_price <= current_price or liq_price > upper_bound:
            continue

        bucket = math.floor(liq_price / bucket_step) * bucket_step
        pressure_map[bucket] = pressure_map.get(bucket, 0.0) + pos.debt_amount
        n_map[bucket] = n_map.get(bucket, 0) + 1
        if pos.debt_amount > max_single_map.get(bucket, 0.0):
            max_single_map[bucket] = pos.debt_amount
        top_candidates.append((pos.debt_amount, borrower))

    if not pressure_map:
        return _empty()

    total_debt_usd = sum(pressure_map.values())
    top_bucket = math.floor((current_price * (1 + BUCKET_SIZE_PCT)) / bucket_step) * bucket_step
    next_level_usd = pressure_map.get(top_bucket, 0.0)

    top_candidates.sort(key=lambda x: -x[0])
    top_borrowers = [b for _, b in top_candidates[:5]]

    return {
        "total_debt_usd":  total_debt_usd,
        "next_level_usd":  next_level_usd,
        "pressure_map":    pressure_map,
        "n_map":           n_map,
        "max_single_map":  max_single_map,
        "n_positions":     len(top_candidates),
        "top_borrowers":   top_borrowers,
    }


def _empty() -> dict:
    return {
        "total_debt_usd":  0.0,
        "next_level_usd":  0.0,
        "pressure_map":    {},
        "n_map":           {},
        "max_single_map":  {},
        "n_positions":     0,
        "top_borrowers":   [],
    }


def get_pressure_summary() -> list[dict]:
    """
    Compute pressure for all watchlist assets.
    Returns list sorted by total_debt_usd descending.
    Used by /pressure TG command.
    """
    from cache.watchlist_cache import snapshot as wl_snapshot
    from cache.price_cache import get_price

    result = []
    for asset in sorted(wl_snapshot().keys()):
        price = get_price(asset)
        if not price or price <= 0:
            continue
        data = compute_pressure(asset, price)
        if data["total_debt_usd"] > 0:
            result.append({"asset": asset, "price": price, **data})

    result.sort(key=lambda x: -x["total_debt_usd"])
    return result


def get_debt_pressure_summary() -> list[dict]:
    """
    Compute debt-side pressure for all debt-side watchlist assets.
    Returns list sorted by total_debt_usd descending.
    """
    from cache.watchlist_cache import snapshot_debt_side
    from cache.price_cache import get_price

    result = []
    for debt_symbol in sorted(snapshot_debt_side().keys()):
        price = get_price(debt_symbol)
        if not price or price <= 0:
            continue
        data = compute_debt_pressure(debt_symbol, price)
        if data["total_debt_usd"] > 0:
            result.append({"asset": debt_symbol, "price": price, **data})

    result.sort(key=lambda x: -x["total_debt_usd"])
    return result
