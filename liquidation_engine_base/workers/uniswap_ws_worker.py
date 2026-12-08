"""
Uniswap V3 WebSocket Swap Worker — Stage 20 (Fast Oracle Gap Detection).

Subscribes to Uniswap V3 Swap events via WebSocket. On each Swap event,
decodes the sqrtPriceX96 field directly from the log and updates the
dex_spot_price cache — no extra eth_call needed.

Latency improvement:
  Before Stage 20:  60s (dex_liquidity_worker polls slot0 every DEX_LIQUIDITY_POLL_SEC)
  After Stage 20:   ~250-500ms (WebSocket push from sequencer)

Architecture:
  WS eth_subscribe("logs") → filter by pool addresses + Swap topic
    ↓
  decode sqrtPriceX96 from log.data[64:96]
    ↓
  update_dex_spot_price(asset, spot_usd)   ← atomic cache update (thread-safe)
    ↓
  publish(DEX_PRICE_UPDATE)                ← triggers oracle_arb_worker

Uniswap V3 Swap event layout (non-indexed data, each field 32-byte padded):
  [0:32]    amount0        int256
  [32:64]   amount1        int256
  [64:96]   sqrtPriceX96   uint160  ← price AFTER the swap
  [96:128]  liquidity      uint128
  [128:160] tick           int24

dex_liquidity_worker continues running for pool TVL updates (slot0 + balanceOf).
Both workers update update_dex_spot_price() — the WS worker's updates win because
they arrive much more frequently; the polling worker's 60s updates are harmless
overwrites with the same (or very slightly different) slot0 value.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Optional

from web3 import Web3

from analysis.dex_liquidity_model import update_dex_spot_price, update_dex_pool_price, update_aerodrome_price
from core.event_bus import publish
from core.event_types import DEX_PRICE_UPDATE
from core.kill_switch import KILL_EVENT
import services.worker_health_monitor as _health
from config import (
    WS_ORACLE,
    COLLATERAL_WHITELIST,
    DEBT_TOKENS,
    UNISWAP_FEE_TIERS,
    BACKRUN_ALT_SELL_FEE,
    UNISWAP_WS_ENABLED,
    UNISWAP_WS_MIN_PRICE_DELTA,
)

# Изолированный WS для uniswap: Chainstack WSS как PRIMARY (независим от Lava),
# Lava WSS как fallback. Alchemy исключён — uniswap некритичен по latency.
# WS_ORACLE_ALT был обнулён (FIX-PROLIV-DIAG-8, QuickNode лимит); теперь Chainstack.
import config as _cfg_uni
_WS_ORACLE_ALT = (getattr(_cfg_uni, "WSS_CHAINSTACK", "")
                  or getattr(_cfg_uni, "WSS_DRPC_KEY", "")
                  or getattr(_cfg_uni, "WSS_DWELLIR", ""))
_UNI_WS_URL = _WS_ORACLE_ALT or WS_ORACLE


# ── Uniswap V3 Swap event topic ───────────────────────────────────────────────

_SWAP_TOPIC = "0x" + Web3.keccak(
    text="Swap(address,address,int256,int256,uint160,uint128,int24)"
).hex()

_UNISWAP_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"

_FACTORY_ABI = [{
    "inputs": [
        {"name": "tokenA", "type": "address"},
        {"name": "tokenB", "type": "address"},
        {"name": "fee",    "type": "uint24"},
    ],
    "name": "getPool",
    "outputs": [{"name": "pool", "type": "address"}],
    "stateMutability": "view",
    "type": "function",
}]

_ZERO_ADDR     = "0x0000000000000000000000000000000000000000"
_STABLE_DEBTS  = {"USDC", "USDT"}   # only these pairs for oracle gap detection


# ── Pool metadata ─────────────────────────────────────────────────────────────

@dataclass
class _PoolInfo:
    coll_sym:       str
    debt_sym:       str    # needed for per-fee-tier cache key
    fee:            int    # pool fee tier (100, 500, 3000, 10000)
    coll_dec:       int
    debt_dec:       int
    token0_is_coll: bool   # True when collateral address < debt address (token0 in V3)
    is_primary:     bool   # True = primary pool (updates main spot cache), False = alt pool
    is_aerodrome:   bool = False  # True = Aerodrome SlipStream pool (updates aerodrome_price_cache)


# ── Price math (mirrors dex_liquidity_worker._spot_from_sqrt) ─────────────────

def _spot_from_sqrt(sqrt_p: int, dec0: int, dec1: int) -> float:
    """
    Compute token1/token0 price in human-readable units from sqrtPriceX96.

    Uniswap V3 encodes sqrt(token1_raw / token0_raw) × 2^96.
    price_raw = (sqrtPriceX96 / 2^96)^2  =  token1_raw per token0_raw
    human price = price_raw × 10^dec0 / 10^dec1
    """
    if sqrt_p == 0:
        return 0.0
    price_raw = (sqrt_p / (2 ** 96)) ** 2
    return price_raw * (10 ** dec0) / (10 ** dec1)


def _decode_spot(log: dict, pool_info: _PoolInfo) -> Optional[float]:
    """
    Decode sqrtPriceX96 from a Uniswap V3 Swap event log and return the
    collateral spot price in USD.

    Returns None if decoding fails or price is invalid.
    """
    data = log.get("data", b"")
    if isinstance(data, str):
        # Use data[2:] not lstrip("0x") — lstrip strips ALL leading '0'/'x' chars
        # which corrupts hex strings that have leading zero bytes (e.g. "0x000...abc")
        data = bytes.fromhex(data[2:] if data.startswith("0x") else data)

    if len(data) < 96:   # need at least 3 × 32 bytes for amount0, amount1, sqrtPriceX96
        return None

    try:
        sqrt_p = int.from_bytes(data[64:96], "big")
    except Exception:
        return None

    if sqrt_p == 0:
        return None

    if pool_info.token0_is_coll:
        # token0 = collateral, token1 = stable → price = stable per collateral (USD)
        spot_usd = _spot_from_sqrt(sqrt_p, pool_info.coll_dec, pool_info.debt_dec)
    else:
        # token0 = stable, token1 = collateral → invert to get stable per collateral
        coll_per_stable = _spot_from_sqrt(sqrt_p, pool_info.debt_dec, pool_info.coll_dec)
        spot_usd = (1.0 / coll_per_stable) if coll_per_stable > 0 else 0.0

    return spot_usd if spot_usd > 0 else None


# ── Pool registry (resolved once at startup via HTTP) ─────────────────────────

def build_pool_map() -> dict[str, _PoolInfo]:
    """
    Resolve pool addresses from the Uniswap V3 Factory and build WS subscription map.

    Tracks TWO pool sets:
      1. Primary pools (UNISWAP_FEE_TIERS): update main dex_spot_cache + per-fee cache
      2. Alt pools (BACKRUN_ALT_SELL_FEE): update per-fee cache only
         Alt pools are the "sell" side in oracle_arb / backrun — their real-time price
         is needed to detect actual cross-pool spread (buy_pool vs sell_pool).

    Returns {pool_address_lower: _PoolInfo}.

    Uses RPC_WARM instead of cold_pool for factory calls:
      - cold_pool is rate-limited (3 req/s) and 429s during startup when all workers
        compete for it simultaneously — WETH/USDC 500 (most critical primary pool)
        frequently fails to resolve.
      - RPC_WARM is a free, no-key provider (Lava on Base, see config.py — was a
        dedicated paid Alchemy key on the Arbitrum fork, no longer true after the
        Phase 6.5 RPC map rewrite). Still outside cold_pool's throttle, but no
        longer a quota-isolated resource — these are one-time getPool() reads
        (~15 calls total) so the burst is negligible even shared with other
        Lava consumers (rpc_protocol_pool PRIMARY, price_worker HTTP fallback).
    """
    from config import RPC_WARM
    _rpc = RPC_WARM
    if not _rpc:
        from services.rpc_cold_pool import get_cold_w3 as _fallback
        w3 = _fallback()
    else:
        w3 = Web3(Web3.HTTPProvider(_rpc, request_kwargs={"timeout": 10}))

    factory = w3.eth.contract(
        address=Web3.to_checksum_address(_UNISWAP_FACTORY),
        abi=_FACTORY_ABI,
    )

    pool_map: dict[str, _PoolInfo] = {}

    # Helper: resolve one pool and add to map (retry once on transient failure)
    def _add_pool(coll_sym, coll_addr, coll_dec, debt_sym, debt_addr, debt_dec, fee, is_primary):
        pool_addr = None
        for attempt in range(2):
            try:
                pool_addr = factory.functions.getPool(
                    Web3.to_checksum_address(coll_addr),
                    Web3.to_checksum_address(debt_addr),
                    fee,
                ).call()
                break
            except Exception as e:
                if attempt == 0:
                    time.sleep(1.5)   # brief backoff before retry
                else:
                    print(f"[UNI_WS] getPool error {coll_sym}/{debt_sym} fee={fee}: {e}")
                    return
        if not pool_addr or pool_addr.lower() == _ZERO_ADDR:
            return
        token0_is_coll = int(coll_addr, 16) < int(debt_addr, 16)
        label = "primary" if is_primary else "alt"
        pool_map[pool_addr.lower()] = _PoolInfo(
            coll_sym       = coll_sym,
            debt_sym       = debt_sym,
            fee            = fee,
            coll_dec       = coll_dec,
            debt_dec       = debt_dec,
            token0_is_coll = token0_is_coll,
            is_primary     = is_primary,
        )
        print(f"[UNI_WS] pool {coll_sym}/{debt_sym} fee={fee} ({label}): {pool_addr[:10]}...")

    # Build lookup helpers
    _coll_by_sym = {info["symbol"]: (addr, info["decimals"]) for addr, info in COLLATERAL_WHITELIST.items()}
    _debt_by_sym = {info["symbol"]: (addr, info["decimals"]) for addr, info in DEBT_TOKENS.items()}
    seen: set[tuple] = set()  # (coll_sym, debt_sym, fee)

    # 1. Primary pools
    for coll_addr, coll_info in COLLATERAL_WHITELIST.items():
        coll_sym = coll_info["symbol"]
        coll_dec = coll_info["decimals"]
        for debt_addr, debt_info in DEBT_TOKENS.items():
            debt_sym = debt_info["symbol"]
            if debt_sym not in _STABLE_DEBTS:
                continue
            debt_dec = debt_info["decimals"]
            fee = UNISWAP_FEE_TIERS.get((coll_sym, debt_sym))
            if fee is None:
                continue
            key = (coll_sym, debt_sym, fee)
            if key in seen:
                continue
            seen.add(key)
            _add_pool(coll_sym, coll_addr, coll_dec, debt_sym, debt_addr, debt_dec, fee, True)

    # 2. Alt (sell-side) pools from BACKRUN_ALT_SELL_FEE
    for (coll_sym, debt_sym), alt_fee in BACKRUN_ALT_SELL_FEE.items():
        key = (coll_sym, debt_sym, alt_fee)
        if key in seen:
            continue  # already tracked as primary at same fee tier
        coll_info_t = _coll_by_sym.get(coll_sym)
        debt_info_t = _debt_by_sym.get(debt_sym)
        if not coll_info_t or not debt_info_t:
            continue
        coll_addr, coll_dec = coll_info_t
        debt_addr, debt_dec = debt_info_t
        seen.add(key)
        _add_pool(coll_sym, coll_addr, coll_dec, debt_sym, debt_addr, debt_dec, alt_fee, False)

    # 3. Aerodrome SlipStream pools (Phase 7, 2026-08-12: was Camelot/Algebra, never
    #    deployed on Base) — same Swap event topic/encoding as UniV3 (verified fork).
    #    Only LST/ETH pairs (threshold 0.85%) — other pairs excluded (Audit #22, 2026-04-20).
    #    fee=5000 used as cache key (distinct from all UniV3 fee tiers: 100/500/3000/10000;
    #    SlipStream pools are actually identified on-chain by tickSpacing, see
    #    config.AERODROME_TICK_SPACING — this synthetic "fee" is only a local cache key).
    #    Addresses + token0 ordering verified on-chain 2026-08-12 (token0()/liquidity()>0):
    #      wstETH (0xc1CB…) > WETH (0x4200…) → WETH=token0    → token0_is_coll=False
    #      weETH  (0x04C0…) < WETH (0x4200…) → weETH=token0   → token0_is_coll=True
    #    (Base address order differs from Arbitrum for wstETH/WETH — the old hardcoded
    #    True/True here was copy-pasted from Arbitrum and never re-verified for Base.)
    _AERODROME_STATIC = [
        ("wstETH", "WETH", "0x861A2922bE165a5Bd41b1E482B49216b465e1B5F", 18, 18, False),
        ("weETH",  "WETH", "0xbD3cd0D9d429b41F0a2e1C026552Bd598294d5E0", 18, 18, True),
    ]
    for c_sym, d_sym, pool_addr, c_dec, d_dec, tok0_is_coll in _AERODROME_STATIC:
        pool_map[pool_addr.lower()] = _PoolInfo(
            coll_sym=c_sym, debt_sym=d_sym,
            fee=5000,
            coll_dec=c_dec, debt_dec=d_dec,
            token0_is_coll=tok0_is_coll,
            is_primary=False,
            is_aerodrome=True,
        )
        print(f"[UNI_WS] pool {c_sym}/{d_sym} aerodrome: {pool_addr[:10]}...")

    print(f"[UNI_WS] {len(pool_map)} pools registered for WS subscription")
    return pool_map


# ── Publish throttle ──────────────────────────────────────────────────────────
# Prevents flooding oracle_arb_worker with DEX_PRICE_UPDATE on every micro-swap.
# Only publishes when price changes by >= UNISWAP_WS_MIN_PRICE_DELTA (default 0.1%).
# Key is (asset, fee) so primary and alt pools throttle independently.

_last_pub: dict[tuple[str, int], float] = {}
_pub_lock = threading.Lock()


def _should_publish(asset: str, fee: int, new_price: float) -> bool:
    """Return True if price change exceeds the minimum delta threshold."""
    with _pub_lock:
        key = (asset, fee)
        prev = _last_pub.get(key, 0.0)
        if prev == 0.0 or abs(new_price - prev) / prev >= UNISWAP_WS_MIN_PRICE_DELTA:
            _last_pub[key] = new_price
            return True
    return False


# ── WS subscriber (async) ─────────────────────────────────────────────────────

async def _heartbeat_loop() -> None:
    """P2 #34: tick the heartbeat every 30s while a WS connection is alive.

    The old heartbeat lived inside the Swap event handler, so on a quiet market (thin pools,
    no swaps for >120s) the watchdog falsely flagged this worker dead even though the WS
    subscription was healthy. A standalone ticker decouples liveness from event arrival.
    """
    while not KILL_EVENT.is_set():
        _health.heartbeat("uniswap_ws_worker")
        await asyncio.sleep(30.0)


async def _ws_swap_worker(pool_map: dict[str, _PoolInfo]) -> None:
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider

    pool_addresses = [Web3.to_checksum_address(a) for a in pool_map]

    while not KILL_EVENT.is_set():
        _hb_task = None
        try:
            async with AsyncWeb3(WebSocketProvider(_UNI_WS_URL)) as w3:

                await w3.eth.subscribe("logs", {
                    "address": pool_addresses,
                    "topics":  [_SWAP_TOPIC],
                })

                print(
                    f"[UNI_WS] WebSocket subscribed — "
                    f"{len(pool_addresses)} Uniswap V3 pools (~250ms oracle gap latency)"
                )

                # P2 #34: heartbeat from a background ticker, not the event handler.
                _hb_task = asyncio.create_task(_heartbeat_loop())

                async for message in w3.socket.process_subscriptions():

                    if KILL_EVENT.is_set():
                        break

                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    if not result:
                        continue

                    # Verify Swap topic (topic[0])
                    topics = result.get("topics", [])
                    if not topics:
                        continue
                    sig = topics[0]
                    sig_hex = ("0x" + sig.hex()) if isinstance(sig, bytes) else str(sig)
                    if sig_hex.lower() != _SWAP_TOPIC.lower():
                        continue

                    # Look up pool metadata
                    addr      = result.get("address", "").lower()
                    pool_info = pool_map.get(addr)
                    if not pool_info:
                        continue

                    # Decode spot price from sqrtPriceX96
                    spot_usd = _decode_spot(result, pool_info)
                    if spot_usd is None:
                        continue

                    # P2 #34: heartbeat moved to _heartbeat_loop() (ticks regardless of swaps)

                    # Always update per-fee-tier cache (used by oracle_arb cross-pool detection)
                    update_dex_pool_price(pool_info.coll_sym, pool_info.debt_sym, pool_info.fee, spot_usd)

                    # Aerodrome SlipStream pool — update dedicated aerodrome price cache
                    if pool_info.is_aerodrome:
                        update_aerodrome_price(pool_info.coll_sym, pool_info.debt_sym, spot_usd)

                    # Fast arb inline check — non-blocking, fires on every Swap event before
                    # the delta filter. Pre-started sender thread executes immediately.
                    try:
                        from services.fast_arb_executor import fast_arb_check as _fast_arb_check
                        _fast_arb_check(pool_info.coll_sym, pool_info.debt_sym, pool_info.fee, spot_usd)
                    except Exception:
                        pass

                    # Only update main spot cache for primary pool (used by oracle_gap_detector)
                    if pool_info.is_primary:
                        update_dex_spot_price(pool_info.coll_sym, spot_usd)

                    # Publish DEX_PRICE_UPDATE on meaningful price changes for BOTH pools.
                    # oracle_arb_worker subscribes to this — it needs to re-check spread
                    # when either the buy pool OR the sell pool gets a swap.
                    if _should_publish(pool_info.coll_sym, pool_info.fee, spot_usd):
                        publish({
                            "type":  DEX_PRICE_UPDATE,
                            "asset": pool_info.coll_sym,
                            "price": spot_usd,
                            "fee":   pool_info.fee,
                            "t":     time.time(),
                        })

        except Exception as e:
            from services.url_mask import mask_urls as _mask_uni   # BR2b (F10): ключ Chainstack в пути
            print(f"[UNI_WS] WebSocket error: {_mask_uni(e)} — reconnecting in 3s")
            # Sleep in 0.1s increments so KILL_EVENT is honored within ~100ms.
            for _ in range(30):
                if KILL_EVENT.is_set():
                    break
                await asyncio.sleep(0.1)
        finally:
            # P2 #34: stop the heartbeat ticker on disconnect so a dead connection
            # stops looking alive; it restarts on the next successful subscribe.
            if _hb_task is not None:
                _hb_task.cancel()
        if KILL_EVENT.is_set():
            return


# ── Entry point ───────────────────────────────────────────────────────────────

def uniswap_ws_worker() -> None:
    """
    Background worker: subscribes to Uniswap V3 Swap events via WebSocket.
    Updates dex_spot_price cache in real-time, enabling ~250ms oracle gap detection.

    Requires:
      WS_ORACLE in .env (WebSocket endpoint)
      UNISWAP_WS_ENABLED=True in config (default True)
    """
    if not UNISWAP_WS_ENABLED:
        print("[UNI_WS] disabled (UNISWAP_WS_ENABLED=False)")
        return

    if not _UNI_WS_URL:
        print("[UNI_WS] no WS endpoint — WS Swap subscription disabled (set WSS_QUICKNODE or WS_ORACLE)")
        return
    if _WS_ORACLE_ALT:
        # R4: только хост — [:50] захватывал ~16 символов ключа Chainstack из пути.
        print(f"[UNI_WS] using isolated WS ({_UNI_WS_URL.split('//')[-1].split('/')[0]})")

    print("[UNI_WS] resolving Uniswap V3 pool addresses...")
    try:
        pool_map = build_pool_map()
    except Exception as e:
        print(f"[UNI_WS] pool map build failed: {e} — worker idle")
        return

    if not pool_map:
        print("[UNI_WS] no pools resolved — worker idle")
        return

    # Outer retry: if asyncio itself crashes (e.g. RuntimeError from event loop),
    # restart the entire async session rather than silently dying.
    while not KILL_EVENT.is_set():
        try:
            asyncio.run(_ws_swap_worker(pool_map))
        except ImportError:
            print("[UNI_WS] AsyncWeb3 not available — WS Swap subscription disabled")
            return
        except Exception as e:
            print(f"[UNI_WS] asyncio error: {e} — restarting asyncio in 5s")
            KILL_EVENT.wait(timeout=5)
        else:
            # _ws_swap_worker exited cleanly (KILL_EVENT set) — stop
            break
