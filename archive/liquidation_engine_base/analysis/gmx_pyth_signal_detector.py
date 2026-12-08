"""
G3 — GMX Pyth → Chainlink Cross-Oracle Signal Detector.

⚠️ WARM P1 #18 (naming): despite the "Pyth" in the name, this code does NOT read
Pyth Network. There is no Pyth SDK / Hermes feed / price-feed-id / price·expo·conf
decode anywhere. The "Pyth side" of the signal is BINANCE CEX, read from price_cache
(populated by cex_price_worker → update_price). Binance spot is used as a *proxy* for
the fresh Pyth price the GMX Keeper consumes (thresholds empirically G1-calibrated;
WBTC excluded due to ~0.28% peg bias). "GMX_PYTH_*" is the historical strategy name.
See docs/Фиксы последовательно/Новые стратегии/04_GMX_PYTH_CHAINLINK_SIGNAL_2026-05-02.md.

Detects when Binance CEX price leads Chainlink oracle by > threshold (CEX-proxy, not
real Pyth). When delta > threshold, Chainlink deviation trigger is likely imminent.

Signal direction we care about: cex_below (collateral price fell on CEX but
Chainlink hasn't updated yet) → Aave HF will drop when Chainlink catches up
→ pre-position for Aave liquidation before competitors react.
"""

from cache.price_cache import get_price, get_oracle_price, get_cex_age_ms, get_oracle_update_age_ms
import config


def detect_signals() -> list[dict]:
    """
    Returns assets where Binance price leads Chainlink by > per-asset threshold.
    Only processes assets in GMX_PYTH_SIGNAL_ASSETS.
    Returns empty list if caches not yet populated.
    """
    assets = getattr(config, "GMX_PYTH_SIGNAL_ASSETS", ["WETH", "ARB", "LINK", "AAVE"])
    default_threshold = getattr(config, "GMX_PYTH_SIGNAL_THRESHOLD", 0.004)
    overrides = getattr(config, "GMX_PYTH_SIGNAL_THRESHOLD_OVERRIDES", {})
    cex_max_age_ms = getattr(config, "GMX_PYTH_CEX_MAX_AGE_MS", 5000)
    oracle_max_age_ms = getattr(config, "GMX_PYTH_ORACLE_MAX_AGE_MS", 600000)

    results = []
    for asset in assets:
        cex_p = get_price(asset)
        chain_p = get_oracle_price(asset)
        if not cex_p or not chain_p or chain_p <= 0 or cex_p <= 0:
            continue

        # WARM P1 #17: don't compute a delta on a STALE CEX price (cex_price_worker hung /
        # never ticked). price_cache carries no timestamp and is also written by Chainlink,
        # so use the dedicated CEX-liveness age. None → no CEX tick ever → skip.
        cex_age = get_cex_age_ms(asset)
        if cex_age is None or cex_age > cex_max_age_ms:
            continue
        # §3 symmetry: also skip if the oracle side is fully frozen (price_worker dead).
        # Large bound so a normal Chainlink heartbeat (minutes for slow assets) is NOT cut off.
        oracle_age = get_oracle_update_age_ms(asset)
        if oracle_age is not None and oracle_age > oracle_max_age_ms:
            continue

        delta = (cex_p - chain_p) / chain_p  # signed: negative = CEX fell
        threshold = overrides.get(asset, default_threshold)

        if abs(delta) < threshold:
            continue

        results.append({
            "asset":        asset,
            "cex_price":    cex_p,
            "oracle_price": chain_p,
            "delta_pct":    delta,
            "direction":    "cex_below" if delta < 0 else "cex_above",
            # Only cex_below is actionable: collateral price fell → Aave HF will drop
            "actionable":   delta < 0,
        })

    return results
