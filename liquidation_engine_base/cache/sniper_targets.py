"""
cache/sniper_targets.py — Dynamic sniper target registry.

Thread-safe dict: address (lowercase) → expiry epoch time.
Targets are auto-added by decision_worker when profit threshold is met,
and auto-removed on successful liquidation, HF recovery, or TTL expiry.

TTL is a safety net — primary removal happens via:
  - execution_worker: on successful liquidation
  - hf_worker: when HF recovers above HF_ATTACK_WINDOW + 0.05 (= 1.08)
"""
import threading
import time

_lock = threading.Lock()
_targets: dict[str, float] = {}  # address.lower() → expiry epoch seconds

_TTL = 1800  # 30 minutes auto-expiry


def add_target(address: str, ttl: int = _TTL) -> bool:
    """Add or refresh a target. Returns True if newly added (not already present)."""
    key = address.lower()
    now = time.time()
    with _lock:
        already = key in _targets and _targets[key] > now
        _targets[key] = now + ttl
        return not already


def remove_target(address: str):
    with _lock:
        _targets.pop(address.lower(), None)


def get_targets() -> list[str]:
    """Return active (non-expired) targets, pruning expired ones."""
    now = time.time()
    with _lock:
        expired = [a for a, exp in _targets.items() if now >= exp]
        for a in expired:
            del _targets[a]
        return list(_targets.keys())


def is_target(address: str) -> bool:
    now = time.time()
    with _lock:
        return _targets.get(address.lower(), 0) > now


def count() -> int:
    return len(get_targets())
