"""
TTL Engine — Time-To-Liquidation prediction.

Оценивает скорость движения цены (velocity, $/sec) по истории Chainlink events
и предсказывает время до ликвидации (ETA, seconds).

Velocity вычисляется по последним VELOCITY_WINDOW точкам (5 событий ≈ ~5 минут).
Это фокусируется на текущем momentum а не долгосрочном тренде.

ETA = distance_to_liq / |velocity|   (только если цена движется к liq_price)

Классификация ETA:
  imminent   < 3s   → force attack_mode независимо от HF
  soon       < 10s  → высокий приоритет
  approaching < 30s → повышенный score
  distant   >= 30s  → normal
"""

import time

# Number of most recent price events to use for velocity computation.
# Smaller window → captures current momentum, less influenced by hours-old data.
_VELOCITY_WINDOW = 5

# Ignore price history points older than this (5 minutes).
_MAX_AGE_SEC = 300


def _compute_velocity(history: list[tuple[float, float]]) -> float:
    """
    Compute $/sec price velocity from price history.

    Positive = price rising. Negative = price dropping (towards liq_price).
    Returns 0.0 if history is too short, all stale, or time window too small.

    Uses simple first→last delta of most recent VELOCITY_WINDOW events —
    robust and low-noise for Chainlink's low-frequency updates (~60s intervals).
    """
    if len(history) < 2:
        return 0.0

    now   = time.time()
    fresh = [(p, t) for p, t in history if now - t <= _MAX_AGE_SEC]

    if len(fresh) < 2:
        return 0.0

    # Focus on most recent VELOCITY_WINDOW events to capture current momentum
    window = fresh[-_VELOCITY_WINDOW:] if len(fresh) >= _VELOCITY_WINDOW else fresh

    p0, t0 = window[0]   # oldest in window
    pN, tN = window[-1]  # most recent

    dt = tN - t0
    if dt < 1.0:  # events too close — can't compute reliable velocity
        return 0.0

    return (pN - p0) / dt  # $/sec


def compute_ttl(
    current_price: float,
    liq_price: float,
    price_history: list[tuple[float, float]],
) -> dict:
    """
    Estimate seconds until current_price reaches liq_price given price history.

    Returns:
        eta_sec    — estimated seconds to liquidation (inf if not approaching)
        velocity   — $/sec (negative = price dropping toward liq_price)
        distance   — current_price - liq_price (positive = safe gap above liq)
        direction  — "approaching" | "moving_away" | "static"
    """
    distance = current_price - liq_price  # positive = we have a gap to close
    velocity = _compute_velocity(price_history)

    if abs(velocity) < 0.0001:  # essentially static
        return {
            "eta_sec":   float("inf"),
            "velocity":  velocity,
            "distance":  distance,
            "direction": "static",
        }

    # Approaching: price dropping (velocity < 0) with gap still open (distance > 0)
    if velocity < 0 and distance > 0:
        eta_sec   = distance / abs(velocity)
        direction = "approaching"

    # Edge case: already below liq_price but price rising — we'll liquidate very soon
    elif distance <= 0:
        eta_sec   = 0.0
        direction = "approaching"

    else:
        # Price moving away from liq_price — not an imminent risk
        eta_sec   = float("inf")
        direction = "moving_away"

    return {
        "eta_sec":   eta_sec,
        "velocity":  velocity,
        "distance":  distance,
        "direction": direction,
    }


def classify_eta(eta_sec: float) -> str:
    """
    Map ETA seconds to urgency label.

    imminent    < 3s    → force attack_mode (don't wait for HF < HF_ATTACK_THRESHOLD)
    soon        < 10s   → high priority, elevated score
    approaching < 30s   → above-average score
    distant    >= 30s   → normal score
    """
    if eta_sec < 3:
        return "imminent"
    elif eta_sec < 10:
        return "soon"
    elif eta_sec < 30:
        return "approaching"
    else:
        return "distant"
