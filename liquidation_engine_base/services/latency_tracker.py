"""
Latency Tracker — Stage 6B: Execution Latency Budget.

Unified recorder for execution pipeline latency.
Called from execution_worker after each tx submission.

Alert thresholds (logs warning if exceeded):
  t_decision > 20 ms
  t_execution > 20 ms
  t_total > 50 ms
"""

import time
from cache.latency_cache import LatencyRecord, record as _record, get_stats


def record_execution(
    t_price_event: float,
    t_hf_detected: float,
    t_decision_done: float,
    t_exec_start: float,
    t_tx_submitted: float,
    borrower: str = "",
    success: bool = None,
) -> None:
    """
    Record a complete latency breakdown for one execution.
    All timestamps are unix epoch floats (time.time()).
    """
    r = LatencyRecord(
        t_price_event=t_price_event,
        t_hf_detected=t_hf_detected,
        t_decision_done=t_decision_done,
        t_exec_start=t_exec_start,
        t_tx_submitted=t_tx_submitted,
        borrower=borrower,
        success=success,
    )
    _record(r)

    # Alert on slow stages
    if r.t_decision_ms > 20:
        print(f"[LATENCY] WARNING: decision slow {r.t_decision_ms:.1f}ms (>{20}ms threshold)")
    if r.t_execution_ms > 20:
        print(f"[LATENCY] WARNING: execution slow {r.t_execution_ms:.1f}ms (>{20}ms threshold)")
    if r.t_total_ms > 50:
        print(f"[LATENCY] WARNING: total slow {r.t_total_ms:.1f}ms (>{50}ms threshold)")

    print(
        f"[LATENCY] hf={r.t_hf_ms:.1f}ms "
        f"decision={r.t_decision_ms:.1f}ms "
        f"queue={r.t_queue_ms:.1f}ms "
        f"exec={r.t_execution_ms:.1f}ms "
        f"total={r.t_total_ms:.1f}ms"
    )
