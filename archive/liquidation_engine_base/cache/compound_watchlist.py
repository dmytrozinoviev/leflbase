"""
Compound watchlist (Phase B / B6, 2026-06-17) — FULLY ISOLATED from the Aave watchlist.

Option B (full isolation): Compound positions live in their OWN watchlist, NOT in the
shared cache.watchlist_cache. This guarantees the Aave WARM/COLD maintenance workers
(position_refresh_worker, attack_window_refresh_worker, hf_worker, decision_worker) —
none of which are protocol-aware — never touch Compound positions:
  • position_refresh_worker would route a Compound borrower into the Aave breakdown
    (AavePositionsFetcher → [] → mark_inactive → evict), fighting the feeder.
  • attack_window_refresh_worker would call Aave getUserAccountData on a non-Aave
    borrower → garbage HF / zombie-evict.
Keeping a separate dict sidesteps all of that with ZERO edits to the Aave workers.

The Compound feeder (workers/compound_scan_worker.py) is the sole writer and owns all
refresh/HF maintenance here. The sniper _scan_loop reads it (in addition to the Aave
watchlist) and dispatches to CompoundAdapter.try_execute. Structure + thread-safety
mirror cache.watchlist_cache (GIL + a lock around dict mutations).
"""

from __future__ import annotations

import threading

_lock = threading.Lock()

# {collateral_symbol → {borrower → Position(protocol="compound")}}
watchlist_by_asset: dict[str, dict] = {}


def add_position(asset: str, borrower: str, position) -> None:
    with _lock:
        watchlist_by_asset.setdefault(asset, {})[borrower] = position


def get_positions(asset: str) -> dict:
    """Snapshot copy — safe to iterate without RuntimeError."""
    with _lock:
        return dict(watchlist_by_asset.get(asset, {}))


def get_borrower_position(asset: str, borrower: str):
    with _lock:
        return watchlist_by_asset.get(asset, {}).get(borrower)


def remove_position(asset: str, borrower: str) -> None:
    with _lock:
        bucket = watchlist_by_asset.get(asset)
        if bucket is not None:
            bucket.pop(borrower, None)


def remove_borrower_all(borrower: str) -> None:
    """Remove a borrower from every collateral bucket (eviction without knowing the coll)."""
    with _lock:
        for bucket in watchlist_by_asset.values():
            bucket.pop(borrower, None)


def snapshot() -> dict:
    with _lock:
        return {a: dict(b) for a, b in watchlist_by_asset.items()}


def all_assets() -> list[str]:
    with _lock:
        return list(watchlist_by_asset.keys())


def count() -> int:
    with _lock:
        return sum(len(b) for b in watchlist_by_asset.values())
