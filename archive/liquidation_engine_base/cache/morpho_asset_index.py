"""
Morpho asset → borrowers index (Phase C / S4 / C8, 2026-07-20) — isolated.

Mirror of cache/compound_asset_index.py. A Morpho position is single-collateral / single-loan
(plan non-goal: no multi-collateral bundle), so unlike Compound its HF reacts to a price move in
exactly two symbols: its collateral and its loan token. The morpho_watchlist keys a position by
its collateral symbol only, so a tick on the LOAN token (e.g. a WETH-loan market when WETH ticks)
would be missed by the plain price wake. This index maps every asset a watchlisted position is
sensitive to → the set of borrowers, so the WARM morpho_hf_worker can re-evaluate exactly the
positions a given tick affects and knows which watchlist bucket (the collateral) to wake.

Maintained by the feeder (set_borrower / remove_borrower); read by the WARM worker.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_asset_to_borrowers: dict[str, set] = {}   # asset → {borrower}
_borrower_assets: dict[str, set] = {}      # borrower → {asset} (for clean removal)
_borrower_coll: dict[str, str] = {}        # borrower → collateral symbol (wake bucket)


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
