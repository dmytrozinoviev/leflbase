"""
Compound asset → borrowers index (Phase B / B8, 2026-06-17) — isolated.

A Compound position's HF reacts to a price move in ANY of its collaterals, but the
compound_watchlist keys positions by their DOMINANT collateral only. This index maps
every collateral (and base) asset a watchlisted position holds → the set of borrowers,
so the WARM compound_hf_worker can re-evaluate exactly the positions a given price tick
affects (incl. non-dominant collaterals), and knows which watchlist bucket to wake.

Maintained by the refresh worker (set_borrower / remove_borrower); read by the WARM worker.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_asset_to_borrowers: dict[str, set] = {}   # asset → {borrower}
_borrower_assets: dict[str, set] = {}      # borrower → {asset} (for clean removal)
_borrower_coll: dict[str, str] = {}        # borrower → dominant collateral symbol (wake bucket)


def set_borrower(borrower: str, assets: list, coll_symbol: str) -> None:
    with _lock:
        old = _borrower_assets.get(borrower, set())
        new = set(assets)
        for a in old - new:
            bucket = _asset_to_borrowers.get(a)
            if bucket:
                bucket.discard(borrower)
        for a in new:
            _asset_to_borrowers.setdefault(a, set()).add(borrower)
        _borrower_assets[borrower] = new
        _borrower_coll[borrower] = coll_symbol


def remove_borrower(borrower: str) -> None:
    with _lock:
        for a in _borrower_assets.pop(borrower, set()):
            bucket = _asset_to_borrowers.get(a)
            if bucket:
                bucket.discard(borrower)
        _borrower_coll.pop(borrower, None)


def borrowers_for(asset: str) -> list:
    with _lock:
        return list(_asset_to_borrowers.get(asset, ()))


def coll_of(borrower: str) -> str:
    with _lock:
        return _borrower_coll.get(borrower, "")
