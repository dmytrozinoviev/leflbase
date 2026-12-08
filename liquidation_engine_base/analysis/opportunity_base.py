"""
BaseOpportunity — unified opportunity model for Stage 12 Unified Opportunity Engine.

All strategies (liquidation, backrun, cascade_arb, oracle_arb, cross_dex_arb, perp_liq_arb)
wrap their strategy-specific data into a BaseOpportunity before publishing to the
RAW_OPPORTUNITY bus. The UOE scores, deduplicates, and ranks them.
"""
import time
from dataclasses import dataclass, field
from typing import Any

# ── Strategy type constants ────────────────────────────────────────────────────

STRATEGY_LIQUIDATION   = "liquidation"
STRATEGY_BACKRUN       = "backrun"
STRATEGY_CASCADE_ARB   = "cascade_arb"
STRATEGY_ORACLE_ARB    = "oracle_arb"
STRATEGY_CROSS_DEX_ARB = "cross_dex_arb"
STRATEGY_PERP_LIQ_ARB  = "perp_liq_arb"

# Priority order — lower int = higher priority in ranked queue
STRATEGY_PRIORITY: dict[str, int] = {
    STRATEGY_CASCADE_ARB:   1,
    STRATEGY_LIQUIDATION:   2,
    STRATEGY_PERP_LIQ_ARB:  3,
    STRATEGY_CROSS_DEX_ARB: 4,
    STRATEGY_ORACLE_ARB:    5,
    STRATEGY_BACKRUN:       6,
}


@dataclass
class BaseOpportunity:
    """
    Unified opportunity model shared by all strategies.

    Fields:
      strategy             — one of STRATEGY_* constants
      asset                — primary asset symbol (e.g. "WETH", "USDC")
      expected_profit_usd  — estimated net profit after gas + fees
      gas_estimate_usd     — estimated gas cost in USD
      slippage_estimate    — expected slippage (0.0 = none, 0.02 = 2%)
      capital_required_usd — flash-loan / capital size in USD
      latency_sensitivity  — 1.0 = normal, 2.0 = high (time-critical)
      risk_score           — 0.0–1.0 (higher = riskier)
      created_at           — unix timestamp when opportunity was detected
      payload              — strategy-specific execution data (Opportunity, dict, etc.)
    """
    strategy: str
    asset: str
    expected_profit_usd: float
    gas_estimate_usd: float
    slippage_estimate: float
    capital_required_usd: float
    latency_sensitivity: float
    risk_score: float
    created_at: float = field(default_factory=time.time)
    payload: Any = None


@dataclass
class RankedOpportunity:
    """
    Output of UnifiedOpportunityEngine — a BaseOpportunity enriched with
    unified_score and strategy_priority for ranked queue ordering.
    """
    base: BaseOpportunity
    unified_score: float
    strategy_priority: int


def make_liquidation_opportunity(
    opp,                    # analysis.opportunity.Opportunity
    gas_estimate_usd: float = 2.0,
    slippage_estimate: float = 0.005,
) -> BaseOpportunity:
    """Wrap a liquidation Opportunity into BaseOpportunity."""
    return BaseOpportunity(
        strategy=STRATEGY_LIQUIDATION,
        asset=opp.collateral_symbol,
        expected_profit_usd=opp.expected_profit,
        gas_estimate_usd=gas_estimate_usd,
        slippage_estimate=slippage_estimate,
        capital_required_usd=opp.debt_to_cover_usd,
        latency_sensitivity=2.0 if opp.attack_mode else 1.0,
        risk_score=0.1,
        created_at=opp.created_at,
        payload=opp,
    )


def make_oracle_arb_opportunity(
    opp: dict,
    gas_estimate_usd: float = 1.5,
) -> BaseOpportunity:
    """Wrap an oracle-arb opportunity dict into BaseOpportunity."""
    return BaseOpportunity(
        strategy=STRATEGY_ORACLE_ARB,
        asset=opp.get("asset", ""),
        expected_profit_usd=opp.get("net_profit_usd", 0.0),
        gas_estimate_usd=gas_estimate_usd,
        slippage_estimate=0.003,
        capital_required_usd=opp.get("trade_size_usd", 0.0),
        latency_sensitivity=1.5,
        risk_score=0.2,
        payload=opp,
    )


def make_cross_dex_arb_opportunity(
    opp,                    # CrossDexOpportunity
    gas_estimate_usd: float = 0.80,
) -> BaseOpportunity:
    """Wrap a CrossDexOpportunity into BaseOpportunity."""
    return BaseOpportunity(
        strategy=STRATEGY_CROSS_DEX_ARB,
        asset=f"{opp.pair[0]}/{opp.pair[1]}",
        expected_profit_usd=opp.expected_profit_usd,
        gas_estimate_usd=gas_estimate_usd,
        slippage_estimate=opp.gap_pct * 0.3,    # rough slippage estimate
        capital_required_usd=opp.trade_size_usd,
        latency_sensitivity=1.5,
        risk_score=0.2,
        created_at=opp.created_at,
        payload=opp,
    )


def make_perp_liq_arb_opportunity(
    opp,                    # PerpLiqArbOpportunity
    gas_estimate_usd: float = 1.5,
) -> BaseOpportunity:
    """Wrap a PerpLiqArbOpportunity into BaseOpportunity."""
    return BaseOpportunity(
        strategy=STRATEGY_PERP_LIQ_ARB,
        asset=opp.asset,
        expected_profit_usd=opp.expected_profit_usd,
        gas_estimate_usd=gas_estimate_usd,
        slippage_estimate=opp.price_impact_pct * 0.5,
        capital_required_usd=opp.trade_size_usd,
        latency_sensitivity=1.8,
        risk_score=0.25,
        payload=opp,
    )


def make_backrun_opportunity(
    opp: dict,
    gas_estimate_usd: float = 1.5,
) -> BaseOpportunity:
    """Wrap a backrun opportunity dict into BaseOpportunity."""
    return BaseOpportunity(
        strategy=STRATEGY_BACKRUN,
        asset=opp.get("collateral_symbol", ""),
        expected_profit_usd=opp.get("estimated_profit_usd", 0.0),
        gas_estimate_usd=gas_estimate_usd,
        slippage_estimate=0.003,
        capital_required_usd=opp.get("liquidation_usd", 0.0) * 0.8,
        latency_sensitivity=1.0,
        risk_score=0.15,
        payload=opp,
    )
