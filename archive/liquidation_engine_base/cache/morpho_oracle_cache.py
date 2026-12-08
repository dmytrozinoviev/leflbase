"""
Morpho per-market oracle freshness cache (Phase C / C7a, 2026-07-20) — isolated, Aave-safe.

Unlike Aave/Compound (one shared Chainlink the engine streams), EACH Morpho market has its
OWN oracle contract: marketParams.oracle.price() = collateral price in loan-token units × 1e36
(ORACLE_PRICE_SCALE). There is no ws_lead / sequencer-lead signal for it (plan §3.1). This tiny
thread-safe cache holds the last on-chain oracle.price() sample per market_id + its timestamp so:
  • the gate can judge PER-MARKET oracle freshness (a stale market oracle → don't trust the
    record's raw HF; the on-chain confirm re-reads it authoritatively before firing, plan §3.4);
  • the WARM/attack refresh workers (S4) keep it warm for the markets on the watchlist.

market_id key: 64-char lowercase hex, NO 0x prefix (matches morpho_positions_fetcher._norm_mid).
Populated by the gate's on-chain confirm and (S4) the refresh workers; read by the gate.
Zero coupling to the Aave/Compound price caches.
"""

from __future__ import annotations

import threading
import time

import config

_lock = threading.Lock()
# market_id_hex -> (oracle_price_raw:int (×1e36), sampled_at_epoch:float)
_store: dict[str, tuple[int, float]] = {}


def _norm(market_id) -> str:
    if isinstance(market_id, (bytes, bytearray)):
        return bytes(market_id).hex()
    s = str(market_id).lower()
    return s[2:] if s.startswith("0x") else s


def set_oracle_price(market_id, price_raw: int, ts: float | None = None) -> None:
    """Record a fresh on-chain oracle.price() sample for `market_id` (ignored if non-positive)."""
    if not price_raw or price_raw <= 0:
        return
    with _lock:
        _store[_norm(market_id)] = (int(price_raw), float(ts if ts is not None else time.time()))


def get_oracle_price(market_id, now: float | None = None) -> int | None:
    """Last-sampled oracle.price() for `market_id`, or None if absent/stale
    (older than MORPHO_ORACLE_PRICE_MAX_AGE_SEC)."""
    max_age = float(getattr(config, "MORPHO_ORACLE_PRICE_MAX_AGE_SEC", 90.0))
    now = now if now is not None else time.time()
    with _lock:
        rec = _store.get(_norm(market_id))
    if not rec:
        return None
    price, ts = rec
    return price if (now - ts) <= max_age else None


def is_fresh(market_id, now: float | None = None) -> bool:
    """True iff a fresh (non-stale) oracle sample exists for `market_id`."""
    return get_oracle_price(market_id, now) is not None


def remove(market_id) -> None:
    with _lock:
        _store.pop(_norm(market_id), None)


def snapshot() -> dict[str, tuple[int, float]]:
    with _lock:
        return dict(_store)
