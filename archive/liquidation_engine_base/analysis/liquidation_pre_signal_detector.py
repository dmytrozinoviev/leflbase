"""
Liquidation Pre-Signal Detector — Stage 19 (Orderflow Strategy Layer).

Aggregates early signals from three sources:
  1. Oracle updates (oracle_tx_worker)     — oracle price just changed
  3. Protocol state changes (protocol_state_worker) — new high-risk borrow/withdraw

For each signal, computes a pre-signal score (0–100) based on:
  - Predicted HF after price change
  - Signal type reliability (oracle > dex > protocol)
  - HF delta velocity (current → predicted)

High-score pre-signals (score > ORDERFLOW_SCORE_THRESHOLD) are fed into
positions_queue for immediate on-chain HF verification.

Integration with existing pipeline:
  Pre-signal → positions_queue → position_breakdown_worker (on-chain verify)
             → watchlist_cache updated → hf_worker → decision_worker → execution
"""

import time
import threading
from dataclasses import dataclass, field
from typing import Optional

from config import PREDICTIVE_HF_THRESHOLD
from cache.price_cache import get_price


# ── Pre-signal dataclass ──────────────────────────────────────────────────────

@dataclass
class PreSignal:
    """
    Early liquidation signal from the Orderflow Layer.
    Represents a position predicted to become liquidatable based on
    oracle update, DEX price move, or protocol state change.
    """
    signal_type:     str     # "oracle" | "dex" | "protocol"
    asset:           str     # collateral asset symbol (e.g. "WETH")
    borrower:        str     # borrower address (empty string for asset-level signals)
    predicted_hf:    float   # estimated HF after price move
    current_hf:      float   # current cached HF (0 if not available)
    predicted_price: float   # predicted new oracle price (0 for protocol events)
    liq_price:       float   # position liq_price (0 for protocol events)
    score:           float   # pre-signal confidence score (0–100)
    trigger_side:    str     = "collateral_down"  # "collateral_down" | "debt_up"
    collateral_symbol: str   = ""
    debt_symbol:     str     = ""
    ts:              float   = field(default_factory=time.time)

    @property
    def is_liquidatable(self) -> bool:
        return 0 < self.predicted_hf < 1.0

    @property
    def is_near_liquidatable(self) -> bool:
        return 1.0 <= self.predicted_hf < PREDICTIVE_HF_THRESHOLD


# ── Signal type weights ───────────────────────────────────────────────────────

# oracle = highest confidence (direct on-chain price observation)
# dex    = medium confidence (DEX price, oracle lag expected)
# protocol = lower confidence (estimated HF delta from event)
_SIGNAL_WEIGHTS = {
    "oracle":   1.00,
    "dex":      0.75,
    "protocol": 0.60,
}


# ── Thread-safe stats ──────────────────────────────────────────────────────────

_lock  = threading.Lock()
_stats = {
    "oracle_signals":   0,
    "dex_signals":      0,
    "protocol_signals": 0,
    "collateral_down_signals": 0,
    "debt_up_signals":  0,
    "liquidatable_pre": 0,   # predicted HF < 1.0
    "near_liq_pre":     0,   # predicted HF 1.0–1.02
}
_last_signals: list[PreSignal] = []   # ring buffer for /orderflow display
_MAX_LAST = 20


def _record_signal(sig: PreSignal) -> None:
    with _lock:
        _stats[f"{sig.signal_type}_signals"] += 1
        _stats[f"{sig.trigger_side}_signals"] += 1
        if sig.is_liquidatable:
            _stats["liquidatable_pre"] += 1
        elif sig.is_near_liquidatable:
            _stats["near_liq_pre"] += 1
        _last_signals.append(sig)
        if len(_last_signals) > _MAX_LAST:
            _last_signals.pop(0)


def get_stats() -> dict:
    with _lock:
        return dict(_stats)


def get_recent_signals(n: int = 10) -> list[PreSignal]:
    with _lock:
        return list(_last_signals[-n:])


# ── Score computation ──────────────────────────────────────────────────────────

def compute_pre_signal_score(
    predicted_hf: float,
    signal_type: str,
    current_hf: float = 0.0,
) -> float:
    """
    Compute pre-signal confidence score (0–100).

    Factors:
      - HF proximity to 1.0: closer → higher base score
      - Signal type weight: oracle (1.0) > dex (0.75) > protocol (0.60)
      - HF delta: position declining fast → velocity bonus (+0 to +15 pts)

    Score interpretation:
      ≥ 80: very high confidence — add to predictive_queue
      ≥ 60: moderate — queue for immediate on-chain HF refresh
      ≥ 35: low — log to DB only
      <  35: too uncertain — skip
    """
    if predicted_hf <= 0:
        return 0.0

    type_weight = _SIGNAL_WEIGHTS.get(signal_type, 0.5)

    # HF proximity score: steep curve near 1.0
    if predicted_hf < 1.0:
        hf_score = 100.0
    elif predicted_hf < 1.02:
        hf_score = 80.0 + (1.02 - predicted_hf) / 0.02 * 20.0   # 80–100
    elif predicted_hf < 1.05:
        hf_score = 50.0 + (1.05 - predicted_hf) / 0.03 * 30.0   # 50–80
    elif predicted_hf < 1.10:
        hf_score = 20.0 + (1.10 - predicted_hf) / 0.05 * 30.0   # 20–50
    else:
        hf_score = max(0.0, 20.0 - (predicted_hf - 1.10) * 40.0)

    # Velocity bonus: HF declining from current → predicted
    velocity_bonus = 0.0
    if current_hf > 0 and current_hf > predicted_hf:
        delta = current_hf - predicted_hf
        velocity_bonus = min(15.0, delta * 100.0)   # max +15 pts at 0.15 HF drop

    raw_score = (hf_score + velocity_bonus) * type_weight
    return min(100.0, max(0.0, raw_score))


# ── Detection functions ────────────────────────────────────────────────────────

def detect_from_oracle_update(
    asset: str,
    new_price: float,
    watchlist_positions: dict,
) -> list[PreSignal]:
    """
    Process Chainlink oracle update → find positions that become liquidatable.

    Called by oracle_tx_worker when AnswerUpdated event is detected.

    Args:
        asset:               collateral symbol (e.g. "WETH")
        new_price:           new oracle price in USD
        watchlist_positions: {borrower: Position} from watchlist_cache.get_positions(asset)

    Returns list of PreSignal sorted by score descending.
    """
    if not watchlist_positions or new_price <= 0:
        return []

    current_price = get_price(asset) or new_price

    signals: list[PreSignal] = []
    for borrower, pos in watchlist_positions.items():
        if pos.liq_price <= 0:
            continue

        predicted_hf = new_price / pos.liq_price
        current_hf   = current_price / pos.liq_price if current_price > 0 else 0.0

        # Only interested in positions approaching or crossing liq threshold
        if predicted_hf > PREDICTIVE_HF_THRESHOLD + 0.05:
            continue

        score = compute_pre_signal_score(predicted_hf, "oracle", current_hf)

        sig = PreSignal(
            signal_type     = "oracle",
            asset           = asset,
            borrower        = borrower,
            predicted_hf    = predicted_hf,
            current_hf      = current_hf,
            predicted_price = new_price,
            liq_price       = pos.liq_price,
            score           = score,
            trigger_side    = "collateral_down",
            collateral_symbol = asset,
            debt_symbol     = getattr(pos, "debt_symbol", ""),
        )
        _record_signal(sig)
        signals.append(sig)

    signals.sort(key=lambda s: s.score, reverse=True)
    return signals


def detect_from_oracle_debt_update(
    debt_symbol: str,
    new_price: float,
    debt_positions: dict,
) -> list[PreSignal]:
    """
    Oracle pre-signal for debt-side liquidations: debt asset price rises.
    """
    if not debt_positions or new_price <= 0:
        return []

    current_price = get_price(debt_symbol) or new_price
    signals: list[PreSignal] = []

    for borrower, pos in debt_positions.items():
        if getattr(pos, "debt_liq_price", 0.0) <= 0:
            continue

        predicted_hf = pos.debt_liq_price / new_price
        current_hf = pos.debt_liq_price / current_price if current_price > 0 else 0.0

        if predicted_hf > PREDICTIVE_HF_THRESHOLD + 0.05:
            continue

        score = compute_pre_signal_score(predicted_hf, "oracle", current_hf)

        sig = PreSignal(
            signal_type="oracle",
            asset=debt_symbol,
            borrower=borrower,
            predicted_hf=predicted_hf,
            current_hf=current_hf,
            predicted_price=new_price,
            liq_price=pos.debt_liq_price,
            score=score,
            trigger_side="debt_up",
            collateral_symbol=getattr(pos, "collateral_symbol", ""),
            debt_symbol=debt_symbol,
        )
        _record_signal(sig)
        signals.append(sig)

    signals.sort(key=lambda s: s.score, reverse=True)
    return signals




def detect_from_protocol_event(
    borrower:   str,
    event_type: str,
    hf_after:   float,
    asset:      str = "",
) -> Optional[PreSignal]:
    """
    Process Aave protocol event for a new borrower → create pre-signal if risky.

    Only "Borrow" and "Withdraw" events decrease HF (increase liquidation risk).
    "Repay" and "Supply" increase HF → not actionable for liquidation hunting.

    Args:
        borrower:   borrower address
        event_type: Aave event type ("Borrow" | "Withdraw" | "Repay" | "Supply")
        hf_after:   estimated HF after event (conservative estimate if not computed)
        asset:      collateral asset symbol if known
    """
    if event_type in ("Repay", "Supply"):
        return None   # HF improves → not actionable

    if hf_after <= 0 or hf_after > PREDICTIVE_HF_THRESHOLD + 0.10:
        return None   # safe or unknown → skip

    score = compute_pre_signal_score(hf_after, "protocol")

    sig = PreSignal(
        signal_type     = "protocol",
        asset           = asset,
        borrower        = borrower,
        predicted_hf    = hf_after,
        current_hf      = 0.0,
        predicted_price = 0.0,
        liq_price       = 0.0,
        score           = score,
        trigger_side    = "collateral_down",
    )
    _record_signal(sig)
    return sig
