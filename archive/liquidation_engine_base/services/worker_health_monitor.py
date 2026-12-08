"""
Worker Health Monitor — Stage 13 (Additional).

Each worker calls heartbeat(name) periodically. This module tracks
last-seen time per worker and exposes get_stats() and unhealthy_workers().

Used by /workers TG command to show which workers are running normally.
"""
import time
import threading

import config

_lock = threading.Lock()
_heartbeats: dict[str, float] = {}  # worker_name -> last_heartbeat_ts
_registered: set[str] = set()


def register(name: str) -> None:
    """Register a worker name. Called once at worker startup."""
    with _lock:
        _registered.add(name)
        _heartbeats[name] = time.time()


def heartbeat(name: str) -> None:
    """Call this periodically from each worker's main loop."""
    with _lock:
        _heartbeats[name] = time.time()
        _registered.add(name)


def unhealthy_workers() -> list[str]:
    """Returns list of registered workers that haven't sent a heartbeat recently."""
    now = time.time()
    timeout = config.WORKER_HEARTBEAT_TIMEOUT_SEC
    with _lock:
        return [
            name for name in _registered
            if now - _heartbeats.get(name, 0) > timeout
        ]


def get_stats() -> dict:
    now = time.time()
    timeout = config.WORKER_HEARTBEAT_TIMEOUT_SEC
    with _lock:
        workers = []
        for name in sorted(_registered):
            last = _heartbeats.get(name, 0)
            age = now - last if last else None
            workers.append({
                "name": name,
                "last_seen_sec": round(age, 1) if age is not None else None,
                "healthy": age is not None and age < timeout,
            })
    return {
        "total": len(_registered),
        "healthy": sum(1 for w in workers if w["healthy"]),
        "unhealthy": sum(1 for w in workers if not w["healthy"]),
        "workers": workers,
    }
