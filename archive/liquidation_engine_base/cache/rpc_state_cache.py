"""
RPC State Cache — Stage 6A: RPC Latency Optimization.

Tracks proactive round-trip latency for each RPC endpoint.
Score = latency_ms + error_rate * 1000.
Lower score = better. Degraded if score > RPC_DEGRADED_THRESHOLD.

Audit09 additions:
  - inclusion_latency_ms: EWMA of actual tx-send → block-included latency (per RPC win)
  - win_count: how many TX hashes this RPC returned first (fastest ACK)
  - record_inclusion(url, inclusion_ms): called from receipt_collector on SUCCESS
  - get_inclusion_stats(): per-RPC inclusion stats for Smart Routing
"""

import threading
import time
from typing import Optional

_lock = threading.Lock()

# {url: RPCState dict}
_states: dict[str, dict] = {}

# Sorted list of URLs by score (best first) — rebuilt after each update
_sorted_urls: list[str] = []

# BROADCAST P2 #8: separate inclusion tracker for WSS broadcast paths.
# WSS labels ("wss1"=first WSS pool, "wss2"=second, by construction order in sniper_loop)
# are not real URLs, so they don't belong in _states (routing/health). Kept here so
# get_wss_inclusion_stats() makes WSS delivery performance visible without polluting
# the HTTP routing state. {label: {"win_count": int, "inclusion_latency_ms": float|None}}
_wss_inclusion: dict[str, dict] = {}


def _build_sorted():
    """Rebuild sorted URL list. Must be called under _lock."""
    healthy = [(url, s) for url, s in _states.items() if s["healthy"]]
    degraded = [(url, s) for url, s in _states.items() if not s["healthy"]]
    _sorted_urls.clear()
    for url, _ in sorted(healthy, key=lambda x: x[1]["score"]):
        _sorted_urls.append(url)
    for url, _ in sorted(degraded, key=lambda x: x[1]["score"]):
        _sorted_urls.append(url)


def register_rpc(url: str) -> None:
    """Register a new RPC endpoint (called once at startup)."""
    with _lock:
        if url not in _states:
            _states[url] = {
                "url":                url,
                "latency_ms":         200.0,   # neutral start (< threshold=800), fast EWMA convergence
                "error_rate":         0.0,
                "score":              200.0,   # was 999 (> threshold=800) — caused 3min convergence lag
                "last_check":         0.0,
                "healthy":            True,
                "errors":             0,
                "total":              0,
                # Audit09: inclusion tracking (real tx delivery stats)
                "inclusion_latency_ms": None,  # EWMA of block inclusion latency
                "win_count":          0,        # TX hash ACK wins (first to respond)
            }
        _build_sorted()


def update_latency(url: str, latency_ms: float, success: bool) -> None:
    """
    Update state after a probe.
    Uses EWMA (α=0.3) for latency smoothing.
    """
    from config import RPC_ERROR_PENALTY, RPC_TIMEOUT_PENALTY, RPC_DEGRADED_THRESHOLD
    with _lock:
        s = _states.get(url)
        if s is None:
            return
        s["total"] += 1
        s["last_check"] = time.time()
        alpha = 0.3

        if success:
            # EWMA smoothing
            s["latency_ms"] = alpha * latency_ms + (1 - alpha) * s["latency_ms"]
            # Decay error rate on success
            s["error_rate"] = max(0.0, s["error_rate"] * 0.9)
        else:
            s["errors"] += 1
            # EWMA on error: penalise latency
            s["latency_ms"] = alpha * RPC_TIMEOUT_PENALTY + (1 - alpha) * s["latency_ms"]
            s["error_rate"] = min(1.0, s["error_rate"] + 0.1)

        s["score"] = s["latency_ms"] + s["error_rate"] * RPC_ERROR_PENALTY
        s["healthy"] = s["score"] < RPC_DEGRADED_THRESHOLD
        _build_sorted()


def get_sorted_urls() -> list[str]:
    """Return RPC URLs sorted by score (fastest/healthiest first)."""
    with _lock:
        return list(_sorted_urls)


def get_states() -> dict[str, dict]:
    """Return a snapshot of all RPC states."""
    with _lock:
        return {url: dict(s) for url, s in _states.items()}


def get_healthy_urls() -> list[str]:
    """Return only healthy RPC URLs sorted by score."""
    with _lock:
        return [url for url in _sorted_urls if _states[url]["healthy"]]


def mark_degraded(url: str) -> None:
    """Force-mark an RPC as degraded (e.g. on connection error)."""
    from config import RPC_DEGRADED_THRESHOLD
    with _lock:
        s = _states.get(url)
        if s:
            s["healthy"] = False
            s["score"] = RPC_DEGRADED_THRESHOLD + 100
            _build_sorted()


def try_recover(url: str) -> None:
    """Reset score for a degraded RPC so it gets re-probed."""
    with _lock:
        s = _states.get(url)
        if s and not s["healthy"]:
            s["score"] = 500.0
            s["latency_ms"] = 500.0
            s["error_rate"] = 0.1
            s["healthy"] = True
            _build_sorted()


# ── Audit09: Inclusion Latency Tracking ──────────────────────────────────────

def record_inclusion(url: str, inclusion_ms: float) -> None:
    """
    Record actual tx inclusion latency for an RPC that won the broadcast race.

    Called from receipt_collector when a TX is confirmed in a block and we know
    which RPC returned the tx_hash first (winning_url from the broadcast collect).

    Uses EWMA α=0.2 — slower decay than probe latency (inclusion is less frequent).
    Increments win_count so routing can prefer RPCs with real delivery wins.
    """
    if not url:
        return
    if url.startswith("wss"):
        # BROADCAST P2 #8: record WSS wins in the dedicated tracker (was silently skipped).
        # Labels "wss1"/"wss2" are stable per sniper construction order → usable as keys.
        with _lock:
            w = _wss_inclusion.get(url)
            if w is None:
                w = {"win_count": 0, "inclusion_latency_ms": None}
                _wss_inclusion[url] = w
            w["win_count"] += 1
            prev = w["inclusion_latency_ms"]
            w["inclusion_latency_ms"] = (
                inclusion_ms if prev is None else 0.2 * inclusion_ms + 0.8 * prev
            )
        return
    with _lock:
        s = _states.get(url)
        if s is None:
            # URL might not be in monitored set — register lightly
            _states[url] = {
                "url": url, "latency_ms": 999.0, "error_rate": 0.0,
                "score": 999.0, "last_check": 0.0, "healthy": True,
                "errors": 0, "total": 0,
                "inclusion_latency_ms": None, "win_count": 0,
            }
            s = _states[url]
        s["win_count"] = s.get("win_count", 0) + 1
        alpha = 0.2
        prev = s.get("inclusion_latency_ms")
        s["inclusion_latency_ms"] = (
            inclusion_ms if prev is None
            else alpha * inclusion_ms + (1 - alpha) * prev
        )


def get_inclusion_stats() -> dict[str, dict]:
    """
    Return per-RPC inclusion stats for Smart Routing decisions.

    Returns dict: url → {win_count, inclusion_latency_ms (or None if no data)}
    Sorted by inclusion_latency_ms ascending (fastest first); unknown latency last.
    """
    with _lock:
        result = {}
        for url, s in _states.items():
            result[url] = {
                "win_count":            s.get("win_count", 0),
                "inclusion_latency_ms": s.get("inclusion_latency_ms"),
            }
    # Sort: known latency ascending, unknown last
    return dict(
        sorted(result.items(),
               key=lambda x: (x[1]["inclusion_latency_ms"] is None,
                               x[1]["inclusion_latency_ms"] or 9999))
    )


def get_wss_inclusion_stats() -> dict[str, dict]:
    """BROADCAST P2 #8: per-WSS-path inclusion stats (win_count + EWMA inclusion latency).

    Mirrors get_inclusion_stats() for the WSS broadcast paths (keys "wss1"/"wss2").
    Lets /rpc-style telemetry show how often the WSS path delivers first and how fast.
    """
    with _lock:
        return {k: dict(v) for k, v in _wss_inclusion.items()}
