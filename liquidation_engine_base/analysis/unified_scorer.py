"""
Unified Scorer — Stage 12.

Calculates a single unified score for any BaseOpportunity regardless of strategy.
Used by UnifiedOpportunityEngine to rank opportunities across strategies.

Score formula:
  unified_score = profit_score + latency_score - risk_penalty + capital_efficiency

Where:
  profit_score      = log(expected_profit_usd)          — rewards high absolute profit
  latency_score     = latency_sensitivity × 1.0         — rewards time-critical opps
  risk_penalty      = slippage_penalty + execution_risk  — penalizes high-risk opps
  capital_efficiency = (profit / capital) × 100         — rewards capital-efficient opps

Example scores:
  liquidation profit=$40  → score ≈ 72
  cross_dex_arb profit=$30 → score ≈ 60
  cascade_arb profit=$120  → score ≈ 85
"""
import math

from analysis.opportunity_base import BaseOpportunity, STRATEGY_PRIORITY


def calculate_unified_score(opp: BaseOpportunity) -> float:
    """
    Calculate unified cross-strategy score for an opportunity.

    Returns a float where higher = better.
    """
    profit = max(opp.expected_profit_usd, 0.01)  # guard log(0)

    # profit_score: log scale so $40 ≈ 3.7, $120 ≈ 4.8, $400 ≈ 6.0
    profit_score = math.log(profit) * 10.0

    # latency_score: time-critical opps get a boost
    # 1.0 = normal (+1.0), 2.0 = very urgent (+2.0)
    latency_score = opp.latency_sensitivity * 1.0

    # risk_penalty: slippage + execution risk
    # 1% slippage → 0.1 penalty; risk_score=0.5 → 2.5 penalty
    slippage_penalty = opp.slippage_estimate * 10.0
    execution_risk   = opp.risk_score * 5.0
    risk_penalty     = slippage_penalty + execution_risk

    # capital_efficiency: profit per $1000 capital deployed
    if opp.capital_required_usd > 0:
        capital_efficiency = (opp.expected_profit_usd / opp.capital_required_usd) * 100.0
    else:
        capital_efficiency = 0.0

    # Strategy priority tiebreaker: higher-priority strategies get a small boost
    priority    = STRATEGY_PRIORITY.get(opp.strategy, 10)
    prio_boost  = max(0.0, (6 - priority) * 0.5)  # cascade_arb (+2.5) … backrun (+0.0)

    score = profit_score + latency_score - risk_penalty + capital_efficiency + prio_boost
    return max(0.0, score)


def score_description(score: float) -> str:
    """Human-readable score tier."""
    if score >= 80:
        return "ELITE"
    if score >= 60:
        return "HIGH"
    if score >= 40:
        return "MEDIUM"
    if score >= 20:
        return "LOW"
    return "MARGINAL"


def apply_protocol_risk(score: float, protocol: str) -> float:
    """
    Stage 16: apply cross-protocol risk multiplier to a unified score.

    Opportunities from less-trusted protocols get a risk penalty proportional
    to (1 - risk_multiplier). Aave (1.0) → no change; Euler (0.85) → -0.75 pts.

    This is additive on top of calculate_unified_score(), called by ProtocolManager.
    """
    import config
    protocol_risk = getattr(config, "PROTOCOL_RISK", {})
    risk_multiplier = protocol_risk.get(protocol, 0.80)

    # Base risk value for protocol uncertainty (tuned so Euler ≈ -0.75 pts)
    base_protocol_risk = 5.0
    risk_penalty = base_protocol_risk * (1.0 - risk_multiplier)

    return max(0.0, score - risk_penalty)
