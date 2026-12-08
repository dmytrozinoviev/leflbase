"""
Sequencer Latency Monitor — Stage 5 (Sequencer-Aware Strategies).

Tracks per-RPC tx submission latency to dynamically rank RPC providers.
Arbitrum sequencer is FIFO — fastest submission wins. This module
identifies which RPC path consistently reaches the sequencer first.

Usage (called from execution_worker after each send attempt):
    record_latency("primary", 145.2)
    record_latency("exec2", 138.7)
    record_latency("exec3", 160.1)

    ranking = get_rpc_ranking()   # ['exec2', 'primary', 'exec3']
    stats   = get_rpc_stats()     # {rpc_name: {avg_ms, p50_ms, p95_ms, min_ms, count}}
"""

import threading
import statistics
from collections import deque

_lock = threading.Lock()
_latencies: dict[str, deque] = {}
_WINDOW = 50  # rolling window per RPC


def record_latency(rpc_name: str, latency_ms: float) -> None:
    """Record a single tx submission latency for an RPC endpoint."""
    with _lock:
        if rpc_name not in _latencies:
            _latencies[rpc_name] = deque(maxlen=_WINDOW)
        _latencies[rpc_name].append(latency_ms)


def get_rpc_stats() -> dict[str, dict]:
    """
    Returns per-RPC stats: avg_ms, p50_ms, p95_ms, min_ms, count.
    Only includes RPCs with >= 3 measurements.
    """
    with _lock:
        result = {}
        for name, q in _latencies.items():
            samples = list(q)
            if len(samples) < 3:
                continue
            s = sorted(samples)
            n = len(s)
            result[name] = {
                "avg_ms": round(statistics.mean(samples), 1),
                "p50_ms": round(statistics.median(s), 1),
                "p95_ms": round(s[max(0, int(n * 0.95) - 1)], 1),
                "min_ms": round(s[0], 1),
                "count":  n,
            }
        return result


def get_fastest_rpc() -> str | None:
    """Returns RPC name with lowest average latency, or None if no data."""
    stats = get_rpc_stats()
    if not stats:
        return None
    return min(stats, key=lambda k: stats[k]["avg_ms"])


def get_rpc_ranking() -> list[str]:
    """Returns all RPC names sorted by average latency (fastest first)."""
    stats = get_rpc_stats()
    return sorted(stats, key=lambda k: stats[k]["avg_ms"])
