"""
Aave State Worker — Stage 14 (Aave State Transition Engine).

Subscribes to AAVE_STATE_UPDATE events published by aave_state_listener.
For each event batch:
  1. Queues affected watchlist borrowers for immediate position refresh
  2. Records HF readings in hf_transition_detector for velocity computation
  3. Routes LiquidationCall events to liquidation_call_monitor

Pipeline:
  AAVE_STATE_UPDATE
    → queue affected borrowers for position_breakdown_worker (refresh)
    → record_hf() for each affected borrower (uses cached price/liq_price)
    → process_liquidation_call() for LiquidationCall events
"""

import queue as _q

from core.event_bus import subscribe
from core.event_types import AAVE_STATE_UPDATE
from core.kill_switch import KILL_EVENT
from queues.positions_queue import add_addresses, PRIORITY_HOT
from cache.watchlist_cache import watchlist_by_asset, snapshot as wl_snapshot
from cache.price_cache import get_price
import analysis.hf_transition_detector as _hf_det


def aave_state_worker():
    """
    Subscribe to AAVE_STATE_UPDATE events and process Aave state changes.
    """
    queue = subscribe(AAVE_STATE_UPDATE)
    print("[AAVE_STATE_WORKER] started")

    while not KILL_EVENT.is_set():
        try:
            event = queue.get(timeout=5.0)
        except _q.Empty:
            continue

        events_data: list[dict] = event.get("events", [])
        if not events_data:
            continue

        # Collect affected borrowers + separate LiquidationCall events
        detected: set[str] = set()
        liquidation_events: list[dict] = []

        for evt in events_data:
            borrower = evt.get("borrower")
            if borrower:
                detected.add(borrower)
            if evt.get("event_type") == "LiquidationCall":
                liquidation_events.append(evt)

        # Filter to known watchlist borrowers for position refresh
        _snap = wl_snapshot()
        tracked: set[str] = set()
        for positions in _snap.values():
            tracked.update(positions.keys())

        to_refresh = list(detected & tracked)

        if to_refresh:
            add_addresses(to_refresh, PRIORITY_HOT)
            print(
                f"[AAVE_STATE_WORKER] {len(to_refresh)}/{len(detected)} "
                f"borrowers queued for refresh "
                f"({len(liquidation_events)} LiquidationCall events in batch)"
            )

        # Update HF transition detector using cached price + cached liq_price.
        # No RPC call here — just uses in-memory data.
        # position_breakdown_worker will refresh with on-chain data shortly.
        for borrower in to_refresh:
            for asset_sym, positions in _snap.items():
                if borrower in positions:
                    pos = positions[borrower]
                    if pos and pos.liq_price > 0:
                        price = get_price(asset_sym) or 0.0
                        if price > 0:
                            hf = price / pos.liq_price
                            _hf_det.record_hf(borrower, hf)
                    break

        # Process LiquidationCall events. WARM P1 #15: use the FAST hot-path — dedup +
        # requeue/cooldown of OUR positions only (0 RPC); competitor analytics is handed to
        # liquidation_analytics_worker so a cascade can't serialize ≥333ms cold-slots here.
        if liquidation_events:
            try:
                from analysis.liquidation_call_monitor import process_liquidation_call_fast
                for liq_evt in liquidation_events:
                    process_liquidation_call_fast(liq_evt)
            except Exception as e:
                print(f"[AAVE_STATE_WORKER] liq_monitor error: {e}")
