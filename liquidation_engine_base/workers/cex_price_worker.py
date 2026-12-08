"""
CEX Price Worker — Stage 15.2: Binance WebSocket aggregated trade stream

Provides price updates 50-150ms BEFORE Chainlink oracle fires, giving the bot
first-mover advantage over competitors reacting to oracle AnswerUpdated events.

Architecture:
  Binance aggTrade WS → parse price → rate-limit filter → PRICE_UPDATE event
  hf_worker receives PRICE_UPDATE (same event as from price_worker) → triggers HF check
  No changes to hf_worker, decision_worker, or execution_worker hot paths.

Streams subscribed:
  ethusdt@aggTrade  → WETH price (most important)
  btcusdt@aggTrade  → WBTC price
  linkusdt@aggTrade → LINK price
  arbusdt@aggTrade  → ARB price

Endpoints (tried in order):
  1. Binance US (stream.binance.us) — works from US-based servers (Vultr NYC etc.)
  2. Binance Global (stream.binance.com) — works from non-US servers

Fallback: if all CEX endpoints fail, engine continues using Chainlink from price_worker.
"""

import asyncio
import json
import time
import threading

from core.event_bus import publish
from core.event_types import PRICE_UPDATE
from core.kill_switch import KILL_EVENT
from cache.price_cache import update_price, notify_update, update_oracle_price, mark_cex_seen
from config import CEX_PRICE_FEED_ENABLED, CEX_PRICE_RATE_LIMIT_PCT

# Binance symbol → internal asset symbol (same for both US and global)
_BINANCE_SYMBOL_MAP: dict[str, str] = {
    # ⚠️ NOT YET REVIEWED FOR BASE (Phase 5.4, 2026-08-05): WBTC/ARB/GMX/LINK don't exist as
    # Base Aave/Compound assets (see config.COLLATERAL_WHITELIST/DEBT_TOKENS, rebuilt this
    # session) — those CEX streams are harmless but unused dead weight on Base, not fixed
    # here (no correctness risk, just wasted subscriptions).
    #
    # cbETH is the one entry that's now actively WRONG, not just unused: verified 2026-08-05
    # that Aave v3 Base's own price oracle DOES have a cbETH feed (Chainlink-compatible
    # "Capped cbETH/ETH/USD", already in config.CHAINLINK_FEEDS) — unlike Arbitrum, which had
    # none, hence this whole CEX-fallback special-case. The degraded-oracle-gate handling
    # for cbETH further down this file (search "cbETH is an Aave LT=0 collateral") was built
    # entirely around that Arbitrum gap; on Base cbETH could likely go through the normal
    # on-chain oracle path like every other asset, removing this special case. NOT changed
    # in this session — this is a logic simplification, not a data substitution, and touches
    # oracle-gate behavior beyond just this file; left for a dedicated follow-up.
    "ethusdt":   "WETH",
    "btcusdt":   "WBTC",
    "linkusdt":  "LINK",
    "arbusdt":   "ARB",
    "gmxusdt":   "GMX",    # Compound cUSDCv3 collateral — supplement to Chainlink GMX/USD
    "cbethusdt": "cbETH",  # kept as a live fallback; see warning above — may be redundant on Base
    "aaveusdt":  "AAVE",   # Aave v3 collateral — supplement to Chainlink AAVE/USD
}

_STREAMS = "/".join(f"{sym}@aggTrade" for sym in _BINANCE_SYMBOL_MAP)

# Ordered endpoints — first successful connection is used; cycle on persistent failure
_CEX_ENDPOINTS: list[dict] = [
    {
        "name": "binance_us",
        "url":  f"wss://stream.binance.us:9443/stream?streams={_STREAMS}",
    },
    {
        "name": "binance_global",
        "url":  f"wss://stream.binance.com:9443/stream?streams={_STREAMS}",
    },
]

# Per-asset last published price for rate limiting
_last_published: dict[str, float] = {}
_last_published_lock = threading.Lock()


def _should_publish(symbol: str, new_price: float) -> bool:
    """Return True if price moved enough to warrant a new PRICE_UPDATE event."""
    with _last_published_lock:
        last = _last_published.get(symbol, 0.0)
        if last <= 0:
            _last_published[symbol] = new_price
            return True
        pct_change = abs(new_price - last) / last * 100.0
        if pct_change >= CEX_PRICE_RATE_LIMIT_PCT:
            _last_published[symbol] = new_price
            return True
        return False


async def _run_endpoint(endpoint: dict) -> bool:
    """
    Connect to one endpoint and stream prices.
    Returns True if connected at least once (even if later disconnected).
    Returns False if connection was rejected immediately (geo-block, auth error etc.).
    """
    import websockets  # type: ignore

    name = endpoint["name"]
    url  = endpoint["url"]
    backoff = 1.0
    ever_connected = False
    fail_count = 0

    while not KILL_EVENT.is_set():
        try:
            async with websockets.connect(
                url,
                ping_interval=20,
                ping_timeout=10,
                close_timeout=5,
            ) as ws:
                print(f"[CEX] {name} connected — {len(_BINANCE_SYMBOL_MAP)} streams")
                ever_connected = True
                backoff = 1.0
                fail_count = 0

                async for raw in ws:
                    if KILL_EVENT.is_set():
                        return True
                    try:
                        msg = json.loads(raw)
                        data   = msg.get("data", {})
                        stream = msg.get("stream", "")

                        symbol_key = stream.split("@")[0] if "@" in stream else ""
                        asset = _BINANCE_SYMBOL_MAP.get(symbol_key)
                        if not asset:
                            continue

                        price = float(data.get("p", 0))
                        if price <= 0:
                            continue

                        # WARM P1 #17: stamp CEX liveness on EVERY accepted tick — BEFORE the
                        # rate-limit filter, so a quiet (sub-threshold) market still proves the
                        # feed is alive. gmx_pyth_signal_detector gates on this age.
                        mark_cex_seen(asset)

                        if not _should_publish(asset, price):
                            continue

                        # Update price cache so position_breakdown / HF calc are consistent
                        update_price(asset, price)
                        # B5: cbETH has no Chainlink feed on Arbitrum — CEX is the only source.
                        # Write oracle_price_cache for cbETH only so oracle gate doesn't block forever.
                        #
                        # ⚠️ P2 #21 (2026-05-30): for cbETH the oracle gate is DEGRADED — "oracle" here
                        # IS the Binance price, written WITHOUT any on-chain confirmation. There is no
                        # on-chain round to cross-check, so Plan 14's inclusion-race protection does NOT
                        # apply to cbETH fires (price is 50-150ms ahead of any on-chain state).
                        # Tolerated today because cbETH is an Aave LT=0 collateral (config.py:615) —
                        # only liquidatable via Compound cWETHv3 / Morpho. If cbETH liquidations become
                        # active, add an on-chain confirm source (cbETH exchangeRate × ETH oracle, the
                        # same composite pattern as LST assets) before relying on this gate.
                        if asset == "cbETH":
                            update_oracle_price(asset, price)
                        notify_update(asset)

                        # Publish PRICE_UPDATE — hf_worker subscribes and processes
                        # this exactly as it does Chainlink oracle updates.
                        # event_bus.publish(event) takes a single dict; "type" must be
                        # the event constant so subscribers keyed on PRICE_UPDATE receive it.
                        publish({
                            "type":   PRICE_UPDATE,
                            "asset":  asset,
                            "price":  price,
                            "t":      time.time(),
                            "source": name,
                        })

                    except (ValueError, KeyError, TypeError):
                        continue

        except Exception as e:
            if KILL_EVENT.is_set():
                return ever_connected
            fail_count += 1
            print(f"[CEX] {name} error: {e} — reconnect in {backoff:.0f}s (fail #{fail_count})")

            # After 3 consecutive failures without ever connecting, give up on this endpoint
            if not ever_connected and fail_count >= 3:
                print(f"[CEX] {name} unreachable after {fail_count} attempts — trying next endpoint")
                return False

            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    return ever_connected


async def _run_cex_ws():
    """Try endpoints in order. If all fail, retry the cycle with backoff."""
    cycle_backoff = 60.0

    while not KILL_EVENT.is_set():
        any_connected = False
        for endpoint in _CEX_ENDPOINTS:
            if KILL_EVENT.is_set():
                return
            connected = await _run_endpoint(endpoint)
            if connected:
                any_connected = True
                # If we land here, the endpoint worked then disconnected — retry it
                break

        if not any_connected:
            # All endpoints rejected — wait before retrying the cycle
            print(f"[CEX] all endpoints failed — retrying cycle in {cycle_backoff:.0f}s")
            await asyncio.sleep(cycle_backoff)
            cycle_backoff = min(cycle_backoff * 2, 300.0)  # B7: exponential backoff, cap 5min


def cex_price_worker():
    """Entry point: run CEX WS in a dedicated asyncio event loop."""
    if not CEX_PRICE_FEED_ENABLED:
        print("[CEX] CEX price feed disabled (CEX_PRICE_FEED_ENABLED=False)")
        return

    print(f"[CEX] Starting CEX price feed ({len(_CEX_ENDPOINTS)} endpoints, {len(_BINANCE_SYMBOL_MAP)} pairs)")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_run_cex_ws())
    finally:
        loop.close()
    print("[CEX] cex_price_worker stopped")
