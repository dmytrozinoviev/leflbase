"""Aave V3.3 close factor + dust-leftover logic (2026-05-23).

Aave V3.3 LiquidationLogic library throws `MustNotLeaveDust()` (selector 0xb629b0e4)
when a partial liquidation would leave residual debt OR collateral below
MIN_LEFTOVER_BASE = $1000 in base currency. This was the root cause of the
0xc376147C WBTC/LUSD repeat-revert loop observed in PROLIV 2026-05-22 logs
(debt=$996, our 50% liquidation = $498 → leftover $498 < $1000 → revert).

Aave V3.3 close-factor rules (from LiquidationLogic.sol):

  MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD = $2000  (8-decimal base)
  MIN_LEFTOVER_BASE                   = $1000  (8-decimal base)
  CLOSE_FACTOR_HF_THRESHOLD           = 0.95

  close_factor = MAX (100%) iff any of:
    - health_factor < 0.95, OR
    - total_collateral_base < $2000, OR
    - total_debt_base       < $2000

  Otherwise close_factor = DEFAULT (50%).

  After applying close factor, if (total_debt - debt_to_cover) is in (0, $1000),
  Aave reverts MustNotLeaveDust (can't leave debt in the dust band).
  Same check for collateral.

This module returns the debt_to_cover (in USD) that respects both rules so we don't
burn nonces on guaranteed reverts.
"""
from typing import Optional

# Aave V3.3 protocol constants (USD equivalents, 0-decimal float)
MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD_USD: float = 2000.0
MIN_LEFTOVER_BASE_USD:                   float = 1000.0
CLOSE_FACTOR_HF_THRESHOLD:               float = 0.95

# Safety buffer: Aave debt accrues interest between our quote and on-chain inclusion.
# Pass slightly more than total_debt for full-liquidation requests; Aave caps internally
# to the actual user debt so we never overpay.
INTEREST_BUFFER: float = 1.001  # +0.1%


def compute_debt_to_cover_usd(
    total_debt_usd: float,
    max_debt_cap_usd: float,
    health_factor: Optional[float] = None,
    total_collateral_usd: Optional[float] = None,
) -> float:
    """Return the debt-to-cover (USD) honoring Aave V3.3 close-factor + dust rules.

    Args:
      total_debt_usd:    user's outstanding debt for this debt asset (USD)
      max_debt_cap_usd:  upper bound from config (MAX_DEBT_USD)
      health_factor:     current HF (optional; if < 0.95 → forces 100% close factor)
      total_collateral_usd: optional; if < $2000 → forces 100% close factor too

    Returns:
      debt_to_cover_usd to pass into the calldata. Aave will cap to user's actual
      debt internally, so a tiny INTEREST_BUFFER is safe.

    Logic:
      1. Apply MAX_DEBT_USD cap to total_debt.
      2. Full-liquidation eligible if any:
           - HF < 0.95
           - capped_debt < $2000
           - total_collateral < $2000
         → return capped_debt × 1.001 (Aave caps to actual user debt).
      3. Otherwise compute 50%; if 50% would leave debt in dust band (0, $1000),
         upgrade to full liquidation.
      4. Otherwise return 50%.
    """
    capped_debt = min(total_debt_usd, max_debt_cap_usd)
    if capped_debt <= 0:
        return 0.0

    full_eligible = (
        (health_factor is not None and health_factor < CLOSE_FACTOR_HF_THRESHOLD)
        or capped_debt < MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD_USD
        or (total_collateral_usd is not None
            and total_collateral_usd < MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD_USD)
    )

    if full_eligible:
        return capped_debt * INTEREST_BUFFER

    half = capped_debt * 0.5
    leftover = capped_debt - half
    if 0.0 < leftover < MIN_LEFTOVER_BASE_USD:
        # 50% would leave dust — upgrade to full
        return capped_debt * INTEREST_BUFFER

    # Also: leftover collateral check (if Aave's bonus eats so much that residual collateral
    # is small). Conservative: if collateral_usd would be reduced below $1000 by partial
    # liq, bump to full.
    if total_collateral_usd is not None and total_collateral_usd > 0:
        # Worst-case bonus 10%; residual collateral after partial
        residual_coll = total_collateral_usd - half * 1.10
        if 0.0 < residual_coll < MIN_LEFTOVER_BASE_USD:
            return capped_debt * INTEREST_BUFFER

    return half


def is_full_liquidation_required(
    total_debt_usd: float,
    max_debt_cap_usd: float,
    health_factor: Optional[float] = None,
) -> bool:
    """Quick predicate: True if Aave will only accept 100% liquidation for this position."""
    capped = min(total_debt_usd, max_debt_cap_usd)
    if capped <= 0:
        return False
    if health_factor is not None and health_factor < CLOSE_FACTOR_HF_THRESHOLD:
        return True
    if capped < MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD_USD:
        return True
    leftover = capped * 0.5
    return 0.0 < leftover < MIN_LEFTOVER_BASE_USD
