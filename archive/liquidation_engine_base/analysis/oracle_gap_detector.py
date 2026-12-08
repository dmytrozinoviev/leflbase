"""
Oracle-DEX Price Gap Detector — Stage 5 (Strategy 4).

Compares Chainlink oracle prices (used by Aave for liquidation triggers)
against Uniswap V3 pool spot prices (used for actual swap execution).

Why this matters:
  - Aave liquidation HF is computed using the Chainlink oracle price.
  - Collateral swap executes at the Uniswap V3 DEX price.
  - Gap between them directly affects realized swap output:
      oracle > DEX (gap > 0): collateral cheaper on DEX → buy more than Aave expects
                               → enhanced profit margin on liquidation
      oracle < DEX (gap < 0): DEX premium → reduced margin, slippage risk

Data source:
  - oracle_price: Chainlink via price_cache (updated every ~50ms by price_worker)
  - dex_price:    Uniswap V3 slot0 via dex_liquidity_model cache
                  (updated every DEX_LIQUIDITY_POLL_SEC by dex_liquidity_worker)

This module is read-only (no RPC calls). dex_liquidity_worker handles data freshness.
"""

from analysis.dex_liquidity_model import get_dex_spot_price
from cache.price_cache import get_oracle_price
from config import ORACLE_GAP_ALERT_PCT, CHAINLINK_FEEDS


def detect_gap(asset: str) -> dict | None:
    """
    Compare Chainlink oracle vs Uniswap V3 DEX spot price for `asset`.

    Returns gap analysis dict if |gap| >= ORACLE_GAP_ALERT_PCT, else None.

    Fields:
        asset               — str
        oracle_price        — float (Chainlink)
        dex_price           — float (Uniswap V3 spot)
        gap_pct             — float signed: + = oracle above DEX, - = DEX above oracle
        direction           — "oracle_above" | "oracle_below"
        profitable_for_liq  — bool: True when oracle > DEX (collateral cheap on DEX)
    """
    oracle_price = get_oracle_price(asset)   # strictly Chainlink, not CEX-blended
    dex_price    = get_dex_spot_price(asset)

    if not oracle_price or not dex_price or dex_price <= 0:
        return None

    gap_pct = (oracle_price - dex_price) / oracle_price  # signed

    if abs(gap_pct) < ORACLE_GAP_ALERT_PCT:
        return None

    return {
        "asset":              asset,
        "oracle_price":       oracle_price,
        "dex_price":          dex_price,
        "gap_pct":            round(gap_pct, 6),
        "direction":          "oracle_above" if gap_pct > 0 else "oracle_below",
        "profitable_for_liq": gap_pct > 0,
    }


def detect_all_gaps() -> list[dict]:
    """
    Check all tracked assets (from CHAINLINK_FEEDS) for oracle-DEX price gaps.
    Returns list of gap dicts for assets exceeding ORACLE_GAP_ALERT_PCT.
    """
    results = []
    for asset in CHAINLINK_FEEDS:
        if asset == "wstETH_ETH":  # ratio feed — skip direct comparison
            continue
        gap = detect_gap(asset)
        if gap:
            results.append(gap)
    return results
