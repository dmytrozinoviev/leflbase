"""
Compound WARM HF worker (Phase B / B8, 2026-06-17) — price-triggered, in-memory.

Mirrors the Aave hf_worker for the isolated Compound watchlist: subscribes to PRICE_UPDATE
and, on a move in any Comet collateral/base asset, recomputes the Comet HF IN MEMORY
(no RPC, from the cached colls_breakdown × fresh prices) for exactly the positions that
asset affects, and wakes the sniper when one nears liquidation.

Why this is needed on top of the shared notify_update: price_worker already wakes the
sniper for the asset that ticked, and the sniper iterates compound_watchlist[asset]. But a
position is keyed by its DOMINANT collateral, so a move in a NON-dominant collateral
(e.g. a WBTC-dominant position that also holds WETH, when WETH ticks) would be missed.
This worker translates a tick in ANY collateral into a wake of the correct dominant
bucket via the compound_asset_index, completing multi-collateral coverage with <50ms
in-memory latency.

The gate (compound_gate) re-checks the oracle-confirmed HF before firing; this worker
only decides WHEN to wake the sniper.
"""

from __future__ import annotations

import time
from queue import Empty

import config
from cache import compound_asset_index as _aidx
from cache import compound_record_cache as _crec
from cache.price_cache import get_price as _get_price, notify_update as _notify_update
from core.event_bus import subscribe
from core.event_types import PRICE_UPDATE
from core.kill_switch import KILL_EVENT
from services.compound_positions_fetcher import COMPOUND_RELEVANT_ASSETS, compute_live_hf

# Wake the sniper when a position's live HF drops below this (just above the 1.0 fire
# line, so the gate gets a chance to confirm via the oracle price).
_WAKE_HF = float(getattr(config, "COMPOUND_WAKE_HF", 1.005))


def compound_hf_worker() -> None:
    queue = subscribe(PRICE_UPDATE)
    print(f"[COMPOUND_HF] WARM worker started (wake_hf<{_WAKE_HF})")
    while not KILL_EVENT.is_set():
        try:
            event = queue.get(timeout=2.0)
        except Empty:
            continue
        try:
            asset = event.get("asset")
            if asset not in COMPOUND_RELEVANT_ASSETS:
                continue
            affected = _aidx.borrowers_for(asset)
            if not affected:
                continue
            wake_buckets: set = set()
            for borrower in affected:
                rec = _crec.get(borrower)
                if not rec:
                    continue
                # Fast CEX/price_cache valuation — just to decide whether to wake.
                hf = compute_live_hf(rec, _get_price)
                if hf is not None and hf < _WAKE_HF:
                    coll = _aidx.coll_of(borrower) or rec.get("collateral_symbol", "")
                    if coll:
                        wake_buckets.add(coll)
            for coll in wake_buckets:
                _notify_update(coll)
        except Exception as e:
            print(f"[COMPOUND_HF] error: {e}")
