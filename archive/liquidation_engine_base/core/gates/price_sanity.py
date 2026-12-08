"""
Protocol-agnostic price sanity bounds (Safety Gate Floor, 2026-06-17).

A WETH is a WETH regardless of the lending protocol — so plausibility bounds are shared.
This catches the EXACT class behind the Compound cold-start incident: during the price
cache warm-up after a restart, WETH was valued at ~$1 (instead of ~$1752), collapsing the
HF of healthy positions to ~0.0006 and spraying false fires. A sanity floor (WETH must be
≥ $100) rejects such a price before it can drive a fire decision.

Bounds are deliberately WIDE (only catch garbage/cold values, never a real market move) and
overridable via config.PRICE_SANITY_BOUNDS / config.PRICE_SANITY_STABLES.
"""

from __future__ import annotations

import config

# symbol -> (min_usd, max_usd). Wide on purpose — only catches cold/garbage, not real moves.
_DEFAULT_BOUNDS: dict[str, tuple[float, float]] = {
    "WETH":   (100.0,   100_000.0),
    "WBTC":   (1_000.0, 5_000_000.0),
    "tBTC":   (1_000.0, 5_000_000.0),
    "wstETH": (100.0,   200_000.0),
    "rETH":   (100.0,   200_000.0),
    "weETH":  (100.0,   200_000.0),
    "ARB":    (0.01,    100.0),
    "GMX":    (0.5,     2_000.0),
    "LINK":   (0.5,     1_000.0),
    "AAVE":   (5.0,     5_000.0),
}
_STABLES: set[str] = set(getattr(config, "PRICE_SANITY_STABLES",
                                 {"USDC", "USDT", "DAI", "GHO", "FRAX", "LUSD"}))
_STABLE_BAND: tuple[float, float] = tuple(getattr(config, "PRICE_SANITY_STABLE_BAND", (0.5, 2.0)))

_BOUNDS: dict[str, tuple[float, float]] = {**_DEFAULT_BOUNDS, **getattr(config, "PRICE_SANITY_BOUNDS", {})}


def is_sane(symbol: str, price: float | None) -> bool:
    """True iff `price` is a plausible USD value for `symbol`. Unknown symbol → require >0
    only (can't bound it, but a zero/negative price is always garbage). None/≤0 → False."""
    if price is None or price <= 0:
        return False
    if symbol in _STABLES:
        return _STABLE_BAND[0] <= price <= _STABLE_BAND[1]
    lo_hi = _BOUNDS.get(symbol)
    if lo_hi is None:
        return price > 0
    return lo_hi[0] <= price <= lo_hi[1]


def bounds_for(symbol: str) -> tuple[float, float] | None:
    if symbol in _STABLES:
        return _STABLE_BAND
    return _BOUNDS.get(symbol)
