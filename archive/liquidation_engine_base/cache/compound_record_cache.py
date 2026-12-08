"""
Compound record cache (Phase B, 2026-06-17) — isolated, Aave-safe.

The shared Position class uses __slots__, so the Comet-specific data the Compound
trigger gate needs to encode calldata (market, comet address, per-collateral breakdown,
flash sizing inputs) cannot be stashed on the Position object. This tiny thread-safe
cache holds that record keyed by borrower instead — zero changes to Position, zero
coupling to the Aave hot path.

Written by workers/compound_scan_worker.py (the feeder) alongside each watchlist
Position(protocol="compound"); read by workers/compound_gate.py at fire time;
evicted when the borrower leaves the watchlist (recovered / liquidated / absorbed).
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_records: dict[str, dict] = {}   # checksum borrower -> fetcher record


def put(borrower: str, record: dict) -> None:
    with _lock:
        _records[borrower] = record


def get(borrower: str) -> dict | None:
    with _lock:
        return _records.get(borrower)


def remove(borrower: str) -> None:
    with _lock:
        _records.pop(borrower, None)


def count() -> int:
    with _lock:
        return len(_records)


def all_borrowers() -> list[str]:
    with _lock:
        return list(_records.keys())
