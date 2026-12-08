"""
RPC Usage Tracker — lightweight CU consumption monitor.

Thread-safe in-memory counter. Resets daily at midnight.
Call record() at each RPC call site; query get_summary() for /rpc Telegram command.

Alchemy CU pricing (Arbitrum One):
  eth_getLogs              75 CU
  eth_call / multicall     26 CU  (per sub-call for multicall — pass n=batch_size)
  eth_blockNumber          17 CU
  eth_chainId              17 CU
  eth_sendRawTransaction   17 CU
  eth_getTransactionReceipt 17 CU
  eth_getTransaction       17 CU
  ws_subscribe              0 CU  (WebSocket subscriptions: free on Alchemy)
"""

import threading
from datetime import date

# ── CU cost table (Alchemy Arbitrum One pricing) ──────────────────────────────
CU: dict[str, int] = {
    "getLogs":       75,
    "call":          26,
    "multicall":     26,   # aggregate3() = 1 eth_call = 26 CU regardless of sub-call count
    "blockNumber":   17,
    "chainId":       17,
    "sendRaw":       17,
    "getReceipt":    17,
    "getTransaction": 17,
    "ping":          17,   # keepalive eth_blockNumber
    "ws":             0,   # WebSocket subscriptions — free
}

RATE_PER_M_CU  = 0.45          # $0.45 per 1M CUs (pay-per-use, 10,000 CU/s throughput)

_lock    = threading.Lock()
_today: date | None = None
_counts: dict[str, dict[str, int]] = {}   # {worker: {call_type: count}}
_cu:     dict[str, int]            = {}   # {worker: total_cu}


def _maybe_reset() -> None:
    """Reset counters if date rolled over. Must be called under _lock."""
    global _today, _counts, _cu
    today = date.today()
    if _today != today:
        _today  = today
        _counts = {}
        _cu     = {}


def record(call_type: str, worker: str = "unknown", n: int = 1) -> None:
    """
    Record n RPC calls of call_type made by worker.

    call_type : one of the keys in CU dict ("getLogs", "call", "multicall", etc.)
    worker    : name of the calling worker/service for per-worker breakdown
    n         : number of sub-calls (useful for multicall batches — pass len(calls))
    """
    cu_per = CU.get(call_type, 26)
    total  = cu_per * n
    with _lock:
        _maybe_reset()
        if worker not in _counts:
            _counts[worker] = {}
            _cu[worker]     = 0
        _counts[worker][call_type] = _counts[worker].get(call_type, 0) + n
        _cu[worker] += total


def get_summary() -> dict:
    """
    Return today's CU usage stats.

    Returns:
        date               : "YYYY-MM-DD"
        daily_cu           : CU consumed today
        monthly_est_cu     : daily_cu × 30 (linear estimate)
        daily_cost_usd     : daily_cu / 1_000_000 × RATE_PER_M_CU
        monthly_est_cost_usd: monthly_est_cu / 1_000_000 × RATE_PER_M_CU
        total_calls        : total RPC calls today
        by_worker          : {worker: cu_total} sorted by descending CU
        by_type            : {call_type: count} aggregated across all workers
    """
    with _lock:
        _maybe_reset()
        daily_cu    = sum(_cu.values())
        monthly_est = daily_cu * 30
        total_calls = sum(sum(v.values()) for v in _counts.values())

        by_worker = dict(sorted(_cu.items(), key=lambda x: -x[1]))

        by_type: dict[str, int] = {}
        for w_counts in _counts.values():
            for ct, cnt in w_counts.items():
                by_type[ct] = by_type.get(ct, 0) + cnt

        return {
            "date":                  str(_today or date.today()),
            "daily_cu":              daily_cu,
            "monthly_est_cu":        monthly_est,
            "daily_cost_usd":        daily_cu / 1_000_000 * RATE_PER_M_CU,
            "monthly_est_cost_usd":  monthly_est / 1_000_000 * RATE_PER_M_CU,
            "total_calls":           total_calls,
            "by_worker":             by_worker,
            "by_type":               dict(sorted(by_type.items(), key=lambda x: -x[1])),
        }
