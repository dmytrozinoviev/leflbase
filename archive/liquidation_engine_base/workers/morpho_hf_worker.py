"""
Morpho WARM HF worker (Phase C / S4 / C8, 2026-07-20) — price-triggered, in-memory (§3.3 hybrid).

Mirrors the Aave hf_worker / compound_hf_worker for the isolated Morpho watchlist: subscribes to
PRICE_UPDATE and, on a move in any relevant symbol, recomputes the Morpho HF IN MEMORY (no RPC,
from the cached record × fresh engine prices) for exactly the positions that symbol affects, and
wakes the sniper when one nears liquidation.

§3.3 hybrid — Morpho has no shared PRICE_UPDATE-priced oracle: each market prices off its own
oracle.price(). But the ONLY markets on the watchlist are those whose collateral is whitelisted
(the scan worker + collateral gate skip exotic RWA), and those markets' oracles wrap the same
Chainlink feeds the engine streams (the common WETH/WBTC/wstETH case) → compute_live_hf_morpho in
the engine USD basis is a good WARM proxy for the wake decision. The authoritative per-market
oracle.price() check still happens in the gate's on-chain confirm (plan §3.4) before firing; this
worker only decides WHEN to wake the sniper. Exotic-oracle markets are never watchlisted, so
there is nothing for this worker to mis-wake.

Why this is needed on top of the shared notify_update: a Morpho position is keyed by its
collateral symbol, but its HF also reacts to a tick on its LOAN token (e.g. a WETH-loan market
when WETH ticks). The morpho_asset_index translates a tick on ANY of a position's two symbols
into a wake of the correct collateral bucket, with <50ms in-memory latency.
"""

from __future__ import annotations

from queue import Empty

import config
from cache import morpho_asset_index as _aidx
from cache import morpho_record_cache as _mrec
from cache.price_cache import (
    get_oracle_price as _get_oracle_price,
    get_price as _get_price,
    notify_update as _notify_update,
)
from core.event_bus import subscribe
from core.event_types import PRICE_UPDATE
from core.kill_switch import KILL_EVENT
from services.morpho_positions_fetcher import compute_live_hf_morpho

# Wake the sniper when a position's live HF drops below this (just above the 1.0 fire line,
# so the gate gets a chance to confirm via the per-market oracle price).
_WAKE_HF = float(getattr(config, "MORPHO_WAKE_HF", 1.005))


def _relevant_assets() -> set:
    """Symbols whose tick can move a watchlisted Morpho HF: whitelisted collaterals + the
    engine's debt tokens + stables (Morpho loan tokens are USDC/USDT/WETH in practice)."""
    syms = {info["symbol"] for info in config.COLLATERAL_WHITELIST.values()}
    syms |= {info["symbol"] for info in config.DEBT_TOKENS.values()}
    syms |= set(config.STABLECOINS)
    return syms


_RELEVANT_ASSETS = _relevant_assets()


def _engine_price_fn(sym: str):
    """USD price for compute_live_hf_morpho (engine oracle basis, plain-price fallback).
    Stables resolve to $1 (no Chainlink feed streamed for them)."""
    if sym in config.STABLECOINS:
        return 1.0
    return _get_oracle_price(sym) or _get_price(sym)


def morpho_hf_worker() -> None:
    queue = subscribe(PRICE_UPDATE)
    print(f"[MORPHO_HF] WARM worker started (wake_hf<{_WAKE_HF})")
    while not KILL_EVENT.is_set():
        try:
            event = queue.get(timeout=2.0)
        except Empty:
            continue
        try:
            asset = event.get("asset")
            if asset not in _RELEVANT_ASSETS:
                continue
            affected = _aidx.borrowers_for(asset)
            if not affected:
                continue
            wake_buckets: set = set()
            for borrower in affected:
                rec = _mrec.get(borrower)
                if not rec:
                    continue
                hf = compute_live_hf_morpho(rec, _engine_price_fn)
                if hf is not None and hf < _WAKE_HF:
                    coll = _aidx.coll_of(borrower) or rec.get("collateral_symbol", "")
                    if coll:
                        wake_buckets.add(coll)
            for coll in wake_buckets:
                _notify_update(coll)
        except Exception as e:
            print(f"[MORPHO_HF] error: {e}")
