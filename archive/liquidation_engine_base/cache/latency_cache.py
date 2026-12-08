"""
Latency Cache — Stage 6B: Execution Latency Budget.

Ring buffer (last 1000 records) of structured execution latency breakdowns.
Memory-only — no DB writes.
"""

import threading
from collections import deque
from typing import Optional

_lock = threading.Lock()
_records: deque = deque(maxlen=1000)


class LatencyRecord:
    """Structured latency breakdown for one execution attempt."""
    __slots__ = (
        "t_price_event",   # float: unix epoch when price_worker received the Chainlink event
        "t_hf_detected",   # float: unix epoch when hf_worker detected candidate
        "t_decision_done", # float: unix epoch when decision_worker created opportunity
        "t_exec_start",    # float: unix epoch when execution_worker started processing
        "t_tx_submitted",  # float: unix epoch when tx send_raw_transaction returned
        "borrower",        # str
        "success",         # bool | None
    )

    def __init__(
        self,
        t_price_event: float,
        t_hf_detected: float,
        t_decision_done: float,
        t_exec_start: float,
        t_tx_submitted: float,
        borrower: str = "",
        success: Optional[bool] = None,
    ):
        self.t_price_event   = t_price_event
        self.t_hf_detected   = t_hf_detected
        self.t_decision_done = t_decision_done
        self.t_exec_start    = t_exec_start
        self.t_tx_submitted  = t_tx_submitted
        self.borrower        = borrower
        self.success         = success

    @property
    def t_hf_ms(self) -> float:
        """hf_worker latency: from price event to HF detection."""
        return max(0.0, (self.t_hf_detected - self.t_price_event) * 1000)

    @property
    def t_decision_ms(self) -> float:
        """decision_worker latency: from HF detection to opportunity created."""
        return max(0.0, (self.t_decision_done - self.t_hf_detected) * 1000)

    @property
    def t_queue_ms(self) -> float:
        """Queue wait: from opportunity created to execution start."""
        return max(0.0, (self.t_exec_start - self.t_decision_done) * 1000)

    @property
    def t_execution_ms(self) -> float:
        """Execution worker: from start to tx submitted."""
        return max(0.0, (self.t_tx_submitted - self.t_exec_start) * 1000)

    @property
    def t_total_ms(self) -> float:
        """Total bot-internal latency: price event → tx submitted."""
        return max(0.0, (self.t_tx_submitted - self.t_price_event) * 1000)


def record(r: LatencyRecord) -> None:
    with _lock:
        _records.append(r)


def get_stats(n: Optional[int] = None) -> dict:
    """
    Compute average latency stats over last n records (all if n is None).
    Returns dict with avg values in ms.
    """
    with _lock:
        items = list(_records)

    if n is not None:
        items = items[-n:]

    if not items:
        return {"n": 0}

    count = len(items)

    def avg(vals):
        return round(sum(vals) / count, 1) if count else 0.0

    def p95(vals):
        s = sorted(vals)
        return round(s[max(0, int(count * 0.95) - 1)], 1) if count else 0.0

    hf_vals  = [r.t_hf_ms for r in items]
    dec_vals = [r.t_decision_ms for r in items]
    q_vals   = [r.t_queue_ms for r in items]
    ex_vals  = [r.t_execution_ms for r in items]
    tot_vals = [r.t_total_ms for r in items]

    return {
        "n":               count,
        "hf_avg_ms":       avg(hf_vals),
        "decision_avg_ms": avg(dec_vals),
        "queue_avg_ms":    avg(q_vals),
        "execution_avg_ms": avg(ex_vals),
        "total_avg_ms":    avg(tot_vals),
        "total_p95_ms":    p95(tot_vals),
    }
