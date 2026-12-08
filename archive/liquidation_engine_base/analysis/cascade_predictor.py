"""
Cascade Predictor — predicts cascade probability for UPCOMING liquidation clusters.

Stage 7 implementation of spec section 14-15:
    cascade_score = liquidation_volume / dex_liquidity

If cascade_score > 1: cascade is likely (pending sell pressure exceeds pool depth).

This is a FORWARD-LOOKING predictor (based on watchlist clusters near current price),
distinct from cascade_detector.py which tracks PAST confirmed liquidations.

Used by:
  - radar_worker: enriches approaching-cluster TG alerts with cascade risk + profit estimate
"""

from analysis.liquidation_radar import get_approaching_clusters
from analysis.dex_liquidity_model import get_pool_tvl
from cache.watchlist_cache import get_positions as _get_positions
from config import CLOSE_FACTOR


def predict_cascade(
    asset: str,
    current_price: float,
    debt_symbol: str = "USDC",
    pct: float = 0.02,
    min_cluster_size: int = 2,
    clusters: list = None,
) -> dict:
    """
    Predict cascade probability for upcoming liquidation clusters within pct% below current_price.

    cascade_score = cluster_debt_usd / pool_tvl_usd
        > 1.0  → HIGH   (sell pressure likely to cascade through pool)
        > 0.3  → MEDIUM (notable pressure, watch closely)
        > 0.0  → LOW    (small relative to pool depth)

    Args:
        asset           — collateral asset symbol (e.g. "WETH")
        current_price   — current oracle price in USD
        debt_symbol     — debt token for pool TVL lookup (default "USDC")
        pct             — price drop % window (default 2%)
        min_cluster_size — minimum positions per bucket to include

    Returns:
        clusters        — list[(bucket_price, [borrowers])] approaching
        n_positions     — total positions in upcoming clusters
        total_debt_usd  — total debt exposure in clusters
        pool_tvl_usd    — estimated pool TVL
        cascade_score   — total_debt_usd / pool_tvl_usd
        cascade_risk    — "HIGH" | "MEDIUM" | "LOW" | "NONE"
        est_profit_usd  — estimated liquidation profit (debt × liq_bonus × close_factor)
    """
    if clusters is None:
        clusters = get_approaching_clusters(
            asset, current_price, pct=pct, min_cluster_size=min_cluster_size
        )

    if not clusters:
        return {
            "clusters":       [],
            "n_positions":    0,
            "total_debt_usd": 0.0,
            "pool_tvl_usd":   0.0,
            "cascade_score":  0.0,
            "cascade_risk":   "NONE",
            "est_profit_usd": 0.0,
        }

    positions = _get_positions(asset)

    # Collect all unique borrowers across approaching clusters
    cluster_borrowers: set[str] = set()
    for _, borrowers in clusters:
        cluster_borrowers.update(borrowers)

    # Sum debt exposure and estimate profit
    total_debt_usd = 0.0
    est_profit_usd = 0.0
    for borrower in cluster_borrowers:
        pos = positions.get(borrower)
        if not pos:
            continue
        debt = pos.debt_amount
        total_debt_usd += debt
        # Profit ≈ debt × close_factor × liq_bonus - swap fees (~0.05% × 2)
        liq_bonus = pos.liq_bonus if pos.liq_bonus else 0.05
        gross = debt * CLOSE_FACTOR * liq_bonus
        est_profit_usd += gross * 0.8  # conservative 20% fee/slippage haircut

    pool_tvl = get_pool_tvl(asset, debt_symbol)
    cascade_score = total_debt_usd / pool_tvl if pool_tvl > 0 else 0.0

    if cascade_score > 1.0:
        risk = "HIGH"
    elif cascade_score > 0.3:
        risk = "MEDIUM"
    elif total_debt_usd > 0:
        risk = "LOW"
    else:
        risk = "NONE"

    return {
        "clusters":       clusters,
        "n_positions":    len(cluster_borrowers),
        "total_debt_usd": total_debt_usd,
        "pool_tvl_usd":   pool_tvl,
        "cascade_score":  cascade_score,
        "cascade_risk":   risk,
        "est_profit_usd": est_profit_usd,
    }
