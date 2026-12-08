"""
Market Fragility Engine — measures structural instability of protocol debt.

Fragility Score = near_liquidations_debt / total_watchlist_debt
  (fraction of total protocol debt that is in the "at-risk" HF zone)

Near-liquidation zone: HF 1.00 – 1.05
  positions this close to liquidation create concentrated sell pressure
  if price drops by just a few percent.

Zones:
  score < 0.20  → stable
  0.20 – 0.50   → fragile
  0.50 – 0.70   → critical
  > 0.70        → cascade mode (execution parameter boost)

LPI (Liquidation Pressure Index) = debt_at_risk / dex_pool_liquidity
  measures how much the DEX pool can absorb forced sells.
  LPI > 1.0 → DEX cannot absorb cascading liquidations cleanly.

cascade_probability = cluster_density × fragility_score
  Radar cluster data × position fragility → probability of cascade.
"""

import threading
import time

from cache.watchlist_cache import watchlist_by_asset, snapshot_debt_side
from analysis.dex_liquidity_model import get_pool_tvl
from analysis.liquidation_radar import get_cluster_map, get_debt_cluster_map
from analysis.debt_side_utils import compute_debt_hf

# ── Thresholds ──────────────────────────────────────────────────────────────
FRAGILITY_HF_NEAR = 1.05   # positions with HF < 1.05 are "near liquidation"
FRAGILITY_HF_DEEP = 1.10   # extended zone (histogram only)

ZONE_STABLE   = 0.20
ZONE_FRAGILE  = 0.50
ZONE_CRITICAL = 0.70   # cascade mode

LPI_SAFE  = 0.50
LPI_RISKY = 1.00

# Primary debt symbol for LPI pool lookup per collateral
_REF_DEBT_SYMBOL: dict[str, str] = {
    "WETH":   "USDC",
    "WBTC":   "USDC",
    "wstETH": "WETH",
    "LINK":   "USDC",
    "ARB":    "USDC",
}

# ── Global fragility state cache ────────────────────────────────────────────
_lock = threading.Lock()
_fragility_state: dict[str, dict] = {}   # asset → latest compute result
_last_update: float = 0.0


def compute_fragility(asset: str, current_price: float) -> dict:
    """
    Compute fragility metrics for a given asset at current_price.

    Returns:
        asset                 — str
        fragility_score       — fraction of total debt in near-liq zone (0–1)
        zone                  — "stable" | "fragile" | "critical"
        cascade_mode          — bool (score > ZONE_CRITICAL)
        near_zone_debt_usd    — total debt_usd with HF 1.00–1.05
        total_watchlist_debt  — total debt_usd across all watchlist positions
        n_near                — positions in HF 1.00-1.05 zone
        n_extended            — positions in HF 1.00-1.10 zone
        n_total               — total watchlist positions for asset
        avg_hf_near           — avg HF of near-zone positions
        histogram             — {bucket_label: count}
        lpi                   — Liquidation Pressure Index
        lpi_zone              — "safe" | "risky" | "cascade_possible"
        cascade_probability   — cluster_density × fragility_score
        dex_liquidity         — pool TVL used for LPI
        price                 — current_price used
        ts                    — timestamp
    """
    if current_price <= 0:
        return _empty(asset)

    positions = watchlist_by_asset.get(asset, {})
    if not positions:
        return _empty(asset)

    near_zone_debt  = 0.0
    total_debt      = 0.0
    n_near          = 0
    n_extended      = 0
    n_total         = 0
    hf_sum_near     = 0.0

    hist: dict[str, int] = {
        "<1.00":     0,
        "1.00-1.02": 0,
        "1.02-1.05": 0,
        "1.05-1.10": 0,
        "1.10+":     0,
    }

    for _borrower, pos in positions.items():
        if pos.liq_price <= 0:
            continue
        n_total  += 1
        debt      = pos.debt_amount
        total_debt += debt
        hf        = current_price / pos.liq_price

        # Histogram
        if hf < 1.00:
            hist["<1.00"] += 1
        elif hf < 1.02:
            hist["1.00-1.02"] += 1
        elif hf < 1.05:
            hist["1.02-1.05"] += 1
        elif hf < 1.10:
            hist["1.05-1.10"] += 1
        else:
            hist["1.10+"] += 1

        # Near zone: HF 1.00–1.05
        if 1.00 <= hf < FRAGILITY_HF_NEAR:
            near_zone_debt += debt
            n_near         += 1
            hf_sum_near    += hf

        # Extended zone: HF 1.00–1.10
        if 1.00 <= hf < FRAGILITY_HF_DEEP:
            n_extended += 1

    if total_debt <= 0:
        return _empty(asset)

    fragility_score = near_zone_debt / total_debt

    if fragility_score >= ZONE_CRITICAL:
        zone = "critical"
    elif fragility_score >= ZONE_FRAGILE:
        zone = "fragile"
    else:
        zone = "stable"

    cascade_mode = fragility_score >= ZONE_CRITICAL
    avg_hf_near  = hf_sum_near / n_near if n_near > 0 else 0.0

    # LPI
    debt_sym  = _REF_DEBT_SYMBOL.get(asset, "USDC")
    dex_tvl   = get_pool_tvl(asset, debt_sym)
    lpi       = near_zone_debt / dex_tvl if dex_tvl > 0 else 0.0

    if lpi >= LPI_RISKY:
        lpi_zone = "cascade_possible"
    elif lpi >= LPI_SAFE:
        lpi_zone = "risky"
    else:
        lpi_zone = "safe"

    # Cascade probability = cluster_density × fragility_score
    clusters      = get_cluster_map(asset, current_price)
    n_clustered   = sum(len(bs) for _, bs in clusters)
    cluster_density   = n_clustered / n_total if n_total > 0 else 0.0
    cascade_probability = cluster_density * fragility_score

    return {
        "asset":                asset,
        "fragility_score":      fragility_score,
        "zone":                 zone,
        "cascade_mode":         cascade_mode,
        "near_zone_debt_usd":   near_zone_debt,
        "total_watchlist_debt": total_debt,
        "n_near":               n_near,
        "n_extended":           n_extended,
        "n_total":              n_total,
        "avg_hf_near":          avg_hf_near,
        "histogram":            hist,
        "lpi":                  lpi,
        "lpi_zone":             lpi_zone,
        "cascade_probability":  cascade_probability,
        "dex_liquidity":        dex_tvl,
        "price":                current_price,
        "ts":                   time.time(),
    }


def _empty(asset: str) -> dict:
    return {
        "asset":                asset,
        "fragility_score":      0.0,
        "zone":                 "stable",
        "cascade_mode":         False,
        "near_zone_debt_usd":   0.0,
        "total_watchlist_debt": 0.0,
        "n_near":               0,
        "n_extended":           0,
        "n_total":              0,
        "avg_hf_near":          0.0,
        "histogram":            {
            "<1.00": 0, "1.00-1.02": 0, "1.02-1.05": 0,
            "1.05-1.10": 0, "1.10+": 0,
        },
        "lpi":                  0.0,
        "lpi_zone":             "safe",
        "cascade_probability":  0.0,
        "dex_liquidity":        0.0,
        "price":                0.0,
        "ts":                   0.0,
    }


def compute_debt_fragility(debt_symbol: str, current_price: float) -> dict:
    """
    Debt-side fragility for positions whose HF degrades when the debt asset rises.
    """
    if current_price <= 0:
        return _empty(debt_symbol)

    positions = snapshot_debt_side().get(debt_symbol, {})
    if not positions:
        return _empty(debt_symbol)

    near_zone_debt = 0.0
    total_debt = 0.0
    n_near = 0
    n_extended = 0
    n_total = 0
    hf_sum_near = 0.0

    hist: dict[str, int] = {
        "<1.00": 0,
        "1.00-1.02": 0,
        "1.02-1.05": 0,
        "1.05-1.10": 0,
        "1.10+": 0,
    }
    unique_pairs: set[tuple[str, str]] = set()

    for _borrower, pos in positions.items():
        if pos.debt_liq_price <= 0:
            continue

        n_total += 1
        debt = pos.debt_amount
        total_debt += debt
        hf = compute_debt_hf(pos, current_price)
        unique_pairs.add((getattr(pos, "collateral_symbol", ""), getattr(pos, "debt_symbol", debt_symbol)))

        if hf < 1.00:
            hist["<1.00"] += 1
        elif hf < 1.02:
            hist["1.00-1.02"] += 1
        elif hf < 1.05:
            hist["1.02-1.05"] += 1
        elif hf < 1.10:
            hist["1.05-1.10"] += 1
        else:
            hist["1.10+"] += 1

        if 1.00 <= hf < FRAGILITY_HF_NEAR:
            near_zone_debt += debt
            n_near += 1
            hf_sum_near += hf

        if 1.00 <= hf < FRAGILITY_HF_DEEP:
            n_extended += 1

    if total_debt <= 0:
        return _empty(debt_symbol)

    fragility_score = near_zone_debt / total_debt
    if fragility_score >= ZONE_CRITICAL:
        zone = "critical"
    elif fragility_score >= ZONE_FRAGILE:
        zone = "fragile"
    else:
        zone = "stable"

    cascade_mode = fragility_score >= ZONE_CRITICAL
    avg_hf_near = hf_sum_near / n_near if n_near > 0 else 0.0
    dex_tvl = sum(get_pool_tvl(coll, debt) for coll, debt in unique_pairs) if unique_pairs else 0.0
    lpi = near_zone_debt / dex_tvl if dex_tvl > 0 else 0.0

    if lpi >= LPI_RISKY:
        lpi_zone = "cascade_possible"
    elif lpi >= LPI_SAFE:
        lpi_zone = "risky"
    else:
        lpi_zone = "safe"

    clusters = get_debt_cluster_map(debt_symbol, current_price)
    n_clustered = sum(len(bs) for _, bs in clusters)
    cluster_density = n_clustered / n_total if n_total > 0 else 0.0
    cascade_probability = cluster_density * fragility_score

    return {
        "asset": debt_symbol,
        "fragility_score": fragility_score,
        "zone": zone,
        "cascade_mode": cascade_mode,
        "near_zone_debt_usd": near_zone_debt,
        "total_watchlist_debt": total_debt,
        "n_near": n_near,
        "n_extended": n_extended,
        "n_total": n_total,
        "avg_hf_near": avg_hf_near,
        "histogram": hist,
        "lpi": lpi,
        "lpi_zone": lpi_zone,
        "cascade_probability": cascade_probability,
        "dex_liquidity": dex_tvl,
        "price": current_price,
        "ts": time.time(),
        "side": "debt_side",
    }


# ── State management (called by fragility_worker) ───────────────────────────

def update_state(asset: str, result: dict) -> None:
    """Update global fragility state for an asset."""
    global _last_update
    with _lock:
        _fragility_state[asset] = result
        _last_update = time.time()


def get_state(asset: str) -> dict | None:
    """Return latest fragility result for an asset, or None."""
    with _lock:
        return _fragility_state.get(asset)


def get_all_states() -> list[dict]:
    """Return all asset fragility states sorted by score descending."""
    with _lock:
        states = list(_fragility_state.values())
    states.sort(key=lambda x: -x["fragility_score"])
    return states


def get_summary() -> dict:
    """
    Global fragility summary across all assets.
    Used by /fragility TG command.
    """
    with _lock:
        states = list(_fragility_state.values())
        last_ts = _last_update

    from cache.price_cache import get_price

    debt_states = []
    for debt_symbol in sorted(snapshot_debt_side().keys()):
        price = get_price(debt_symbol)
        debt_states.append(compute_debt_fragility(debt_symbol, price or 0.0))

    if not states and not debt_states:
        return {
            "assets":              [],
            "debt_assets":         [],
            "global_cascade_mode": False,
            "max_fragility":       0.0,
            "max_debt_fragility":  0.0,
            "total_debt_at_risk":  0.0,
            "total_debt_side_at_risk": 0.0,
            "last_update":         last_ts,
        }

    max_frag         = max((s["fragility_score"] for s in states), default=0.0)
    max_debt_frag    = max((s["fragility_score"] for s in debt_states), default=0.0)
    total_at_risk    = sum(s["near_zone_debt_usd"] for s in states)
    total_debt_at_risk = sum(s["near_zone_debt_usd"] for s in debt_states)
    global_cascade   = any(s["cascade_mode"] for s in states) or any(s["cascade_mode"] for s in debt_states)

    return {
        "assets":              sorted(states, key=lambda x: -x["fragility_score"]),
        "debt_assets":         sorted(debt_states, key=lambda x: -x["fragility_score"]),
        "global_cascade_mode": global_cascade,
        "max_fragility":       max_frag,
        "max_debt_fragility":  max_debt_frag,
        "total_debt_at_risk":  total_at_risk,
        "total_debt_side_at_risk": total_debt_at_risk,
        "last_update":         last_ts,
    }
