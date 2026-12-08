"""
Comet price cache (Phase B / B9-FIX, 2026-06-17).

Comet's isLiquidatable() prices each asset through its OWN price feed
(getAssetInfoByAddress(asset).priceFeed / baseTokenPriceFeed), NOT the Aave-resolved
Chainlink aggregator the engine tracks for its hot path. Verified on-chain: the USDC
Comet prices WETH via 0xb2988bda…db406 while the engine's WETH oracle aggregator is
0xc1720A82…879B1 — different contracts. At a borderline HF (0.9998) that gap is enough
to flip Comet's verdict → absorb() reverts NotLiquidatable() (0xddeb79ba).

This cache holds Comet's authoritative per-asset price (1e8-scaled → USD) sampled by the
refresh worker via Comet.getPrice(priceFeed), alongside the engine's own price captured
at the SAME instant. That pairing yields a "basis ratio" (comet / ours) so the gate can
re-express a real-time oracle reading in Comet's basis — keeping real-time reactivity
while pricing in Comet's terms. Authoritative fire correctness is still backstopped by a
per-fire on-chain isLiquidatable() confirm (see workers/compound_gate.py).
"""

from __future__ import annotations

import threading
import time

import config

_lock = threading.Lock()
# symbol -> (comet_price_usd, our_price_at_capture, captured_at_epoch)
_store: dict[str, tuple[float, float, float]] = {}


def set_comet_price(symbol: str, comet_price: float, our_price: float, ts: float | None = None) -> None:
    """Record Comet's feed price for `symbol` plus the engine's own price at the same sample
    instant (for the basis ratio). The Comet price ALWAYS stores when positive (it is the
    authoritative on-chain value); the engine price is used for the ratio ONLY when it is
    plausibly the same asset (within 2× of the Comet price). A missing engine price (stables
    have none) or a cold/garbage one (WETH ~$1 during warm-up) falls back to ratio 1.0 — never
    poisons the basis and never blocks the Comet price from seeding (else engine_warm sticks)."""
    if not comet_price or comet_price <= 0:
        return
    if not our_price or our_price <= 0 or not (0.5 <= our_price / comet_price <= 2.0):
        our_price = comet_price  # ratio 1.0 — use Comet price as-is
    with _lock:
        _store[symbol] = (float(comet_price), float(our_price), float(ts if ts is not None else time.time()))


def get_comet_price(symbol: str, now: float | None = None) -> float | None:
    """Comet's last-sampled feed price for `symbol`, or None if absent/stale."""
    max_age = float(getattr(config, "COMPOUND_COMET_PRICE_MAX_AGE_SEC", 90.0))
    now = now if now is not None else time.time()
    with _lock:
        rec = _store.get(symbol)
    if not rec:
        return None
    comet_price, _our, ts = rec
    return comet_price if (now - ts) <= max_age else None


def comet_basis_price(symbol: str, live_price: float | None, now: float | None = None) -> float | None:
    """Re-express a real-time `live_price` (engine feed) in Comet's price basis using the
    last fresh basis ratio (comet/ours). Falls back to `live_price` when no fresh ratio is
    available, and to the raw Comet price when `live_price` is missing. Returns None only
    when nothing usable exists."""
    max_age = float(getattr(config, "COMPOUND_COMET_PRICE_MAX_AGE_SEC", 90.0))
    now = now if now is not None else time.time()
    with _lock:
        rec = _store.get(symbol)
    fresh = bool(rec) and (now - rec[2]) <= max_age
    if live_price and live_price > 0:
        if fresh:
            comet_price, our_price, _ts = rec
            if our_price > 0:
                return live_price * (comet_price / our_price)
        return float(live_price)  # no fresh ratio → use engine price unchanged
    # no live price → best effort: raw Comet price if fresh
    return rec[0] if fresh else None


def snapshot() -> dict[str, tuple[float, float, float]]:
    with _lock:
        return dict(_store)
