"""
Scoring model. Score = 0-100.

6-component baseline (eta_sec=None):
    distance    25% — closeness to liquidation threshold (HF)
    profit      25% — expected profit USD
    pgr         15% — profit-to-gas ratio
    liquidity   15% — collateral asset liquidity tier
    competition 10% — historical avg time-to-close (TTC)
    revert      10% — historical revert rate

7-component with TTL (eta_sec provided):
    distance    22% — closeness to liquidation threshold (HF)
    profit      22% — expected profit USD
    pgr         14% — profit-to-gas ratio
    liquidity   14% — collateral asset liquidity tier
    competition  9% — historical avg time-to-close (TTC)
    revert       9% — historical revert rate
    ttl         10% — Time-To-Liquidation urgency

competition and revert use cold-start defaults until MIN_SAMPLES_FOR_STATS
executions are accumulated.

Actions by total score:
    >= 85 → execute_immediate
    >= 75 → execute
    >= 60 → watch
     < 60 → ignore
"""

from config import (
    COLD_START_COMPETITION_SCORE,
    COLD_START_REVERT_SCORE,
    MIN_SAMPLES_FOR_STATS,
    HF_CROSS_SCORE_BONUS,
)

WEIGHTS = {
    "distance":    0.25,
    "profit":      0.25,
    "pgr":         0.15,
    "liquidity":   0.15,
    "competition": 0.10,
    "revert":      0.10,
}

# Weights when TTL is available (7 components, sum = 1.0)
WEIGHTS_TTL = {
    "distance":    0.22,
    "profit":      0.22,
    "pgr":         0.14,
    "liquidity":   0.14,
    "competition": 0.09,
    "revert":      0.09,
    "ttl":         0.10,
}


def distance_score(hf: float) -> float:
    if hf < 1.0:
        return 100.0
    elif hf < 1.02:
        return 80.0
    elif hf < 1.05:
        return 60.0
    elif hf < 1.10:
        return 40.0
    else:
        return 20.0


def profit_score(expected_profit_usd: float) -> float:
    if expected_profit_usd >= 50:
        return 100.0
    elif expected_profit_usd >= 30:
        return 80.0
    elif expected_profit_usd >= 20:
        return 60.0
    elif expected_profit_usd >= 15:
        return 40.0
    else:
        return 0.0


def pgr_score(pgr: float) -> float:
    if pgr >= 6:
        return 100.0
    elif pgr >= 5:
        return 80.0
    elif pgr >= 4:
        return 60.0
    elif pgr >= 3:
        return 40.0
    else:
        return 0.0


def liquidity_score(collateral_symbol: str) -> float:
    if collateral_symbol in ("WETH", "WBTC"):
        return 100.0
    elif collateral_symbol == "wstETH":
        return 85.0
    elif collateral_symbol in ("LINK", "ARB"):
        return 70.0
    else:
        return 50.0


def competition_score(avg_ttc_sec: float | None, n_samples: int) -> float:
    """
    TTC = time from decision to tx receipt (elapsed_ms / 1000).
    Longer TTC = less competition = better for us.
    """
    if avg_ttc_sec is None or n_samples < MIN_SAMPLES_FOR_STATS:
        return float(COLD_START_COMPETITION_SCORE)
    if avg_ttc_sec > 15:
        return 100.0
    elif avg_ttc_sec >= 10:
        return 80.0
    elif avg_ttc_sec >= 5:
        return 50.0
    else:
        return 20.0


def ttl_score(eta_sec: float | None) -> float:
    """
    Score based on Time-To-Liquidation urgency.
    Lower ETA = higher urgency = higher score.
    Returns 50 (neutral) when ETA is unknown or infinite.
    """
    if eta_sec is None or eta_sec == float("inf") or eta_sec <= 0:
        return 50.0   # neutral — no price history yet
    if eta_sec < 3:
        return 100.0  # imminent — forced attack anyway
    elif eta_sec < 10:
        return 90.0   # soon
    elif eta_sec < 30:
        return 70.0   # approaching
    elif eta_sec < 120:
        return 50.0   # distant-normal
    else:
        return 30.0   # distant or moving away


def revert_score(revert_rate: float | None, n_samples: int) -> float:
    """
    revert_rate = fraction of executions that reverted (0.0–1.0).
    Lower revert rate = better.
    """
    if revert_rate is None or n_samples < MIN_SAMPLES_FOR_STATS:
        return float(COLD_START_REVERT_SCORE)
    pct = revert_rate * 100
    if pct < 10:
        return 100.0
    elif pct < 20:
        return 70.0
    elif pct < 30:
        return 40.0
    else:
        return 0.0


def calculate_score(
    hf: float,
    expected_profit_usd: float,
    pgr: float,
    collateral_symbol: str,
    avg_ttc_sec: float | None = None,
    revert_rate: float | None = None,
    n_samples: int = 0,
    eta_sec: float | None = None,
) -> dict:
    """
    Calculate total score (0-100) and all components.

    When eta_sec is provided, uses 7-component WEIGHTS_TTL (includes TTL urgency).
    When eta_sec is None, uses 6-component WEIGHTS (backwards compatible).

    Returns dict with total_score, all component scores, and action.
    """
    d = distance_score(hf)
    p = profit_score(expected_profit_usd)
    g = pgr_score(pgr)
    l = liquidity_score(collateral_symbol)
    c = competition_score(avg_ttc_sec, n_samples)
    r = revert_score(revert_rate, n_samples)

    if eta_sec is not None:
        t = ttl_score(eta_sec)
        total = (
            d * WEIGHTS_TTL["distance"]
            + p * WEIGHTS_TTL["profit"]
            + g * WEIGHTS_TTL["pgr"]
            + l * WEIGHTS_TTL["liquidity"]
            + c * WEIGHTS_TTL["competition"]
            + r * WEIGHTS_TTL["revert"]
            + t * WEIGHTS_TTL["ttl"]
        )
    else:
        t = None
        total = (
            d * WEIGHTS["distance"]
            + p * WEIGHTS["profit"]
            + g * WEIGHTS["pgr"]
            + l * WEIGHTS["liquidity"]
            + c * WEIGHTS["competition"]
            + r * WEIGHTS["revert"]
        )

    if total >= 85:
        action = "execute_immediate"
    elif total >= 75:
        action = "execute"
    elif total >= 60:
        action = "watch"
    else:
        action = "ignore"

    return {
        "total_score":       round(total, 2),
        "distance_score":    d,
        "profit_score":      p,
        "pgr_score":         g,
        "liquidity_score":   l,
        "competition_score": c,
        "revert_score":      r,
        "ttl_score":         t,
        "action":            action,
    }
