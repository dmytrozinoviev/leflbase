"""
DEX Liquidity Worker — Stage 5 (Strategy 6: Automatic DEX Liquidity Scanner).

Background worker that periodically fetches Uniswap V3 pool state for
all tracked (collateral, stable_debt) pairs. Updates two caches:

1. dex_spot_price cache  — live Uniswap V3 pool spot price (USD per collateral).
   Consumed by: oracle_gap_detector → cross_dex_arbitrage, decision_worker.

2. pool_tvl cache        — approximate in-range pool depth (USD).
   Consumed by: backrun_arbitrage_engine, cascade_arbitrage_engine.

Spot price derivation (Uniswap V3 slot0):
  sqrtPriceX96 encodes sqrt(token1/token0 in raw units) × 2^96.
  price_raw = (sqrtPriceX96 / 2^96)^2   ← token1_units per token0_unit

  If token0 = collateral (lower address):
      spot_usd = price_raw × 10^dec0 / 10^dec1
  If token0 = stable_debt (lower address):
      price_raw = stable_units / coll_units  → spot_usd = 1 / (price_raw × 10^dec0 / 10^dec1)
      (inverted: we want coll price in stable, not stable price in coll)

  For LST/WETH pairs (wstETH fee=100, weETH fee=100 on Base — see _LST_WETH_PAIRS):
  result is WETH ratio, not USD. Stored in _dex_pool_price_cache and consumed by
  lst_oracle_arb_detector as ratio.

Pool TVL estimate: 2 × (token0_balance_in_pool × spot_price_per_token0)
  Simple but sufficient for arb profit estimation.

Poll interval: DEX_LIQUIDITY_POLL_SEC (default 60s).
First poll runs immediately on startup (no initial wait) — D5 fix.

Multicall3 batch (rework 2026-06-03):
  All slot0 + balanceOf (UniV3 + Aerodrome) are batched into a single Multicall3
  aggregate3 call (≤50 sub-calls per batch). Fluid getPoolReserves batching removed
  2026-08-12 (§7-R P0) — see _FLUID_LST_POOLS note below.
  Poll body: ~69 cold_slot → 2 cold_slot.  Duration: ~30s → <1s.

Fixes applied (Audit #46):
  D1 — acquire_cold_slot() before every aggregate3 batch (was: per eth_call)
  D2 — mc3 Contract rebuilt on w3 rotation (web3.py Contract is provider-bound)
  D3 — retry getPool in main loop for pools that failed at startup
  D5 — first poll runs immediately, then waits DEX_LIQUIDITY_POLL_SEC
  D6 — _prev_dex_price keyed by (coll_sym, debt_sym, fee), not coll_sym alone
  D9 — warning log when < half of primary pairs updated
"""

import time

from eth_abi import decode as _abi_decode
from web3 import Web3

from analysis.dex_liquidity_model import (
    update_dex_spot_price,
    update_pool_tvl,
    update_pool_tvl_by_fee,
    update_dex_pool_price,
    update_aerodrome_liq_tvl,
    update_aerodrome_weth_available,
)
from analysis.sequencer_queue_estimator import record_block
from cache.price_cache import get_price
from core.kill_switch import KILL_EVENT
import services.worker_health_monitor as _health
from config import (
    DEX_LIQUIDITY_POLL_SEC,
    COLLATERAL_WHITELIST, DEBT_TOKENS, UNISWAP_FEE_TIERS, BACKRUN_ALT_SELL_FEE,
    WETH_ADDRESS, WBTC_ADDRESS,
)

# Uniswap V3 Factory, Base — NOT the same address as Arbitrum/Ethereum (not a
# deterministic deployment like Multicall3). Verified on-chain 2026-08-05: code present,
# owner() call succeeds, getPool(WETH, USDC, 500) returns a live non-zero pool address.
_FACTORY_ADDR = "0x33128a8fC17869897dcE68Ed026d694621f6FDfD"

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

_MULTICALL3_ADDR = "0xcA11bde05977b3631167028862bE2a173976CA11"

_AGGREGATE3_ABI = [{
    "inputs": [{"components": [
        {"name": "target",       "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData",     "type": "bytes"},
    ], "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success",    "type": "bool"},
        {"name": "returnData", "type": "bytes"},
    ], "name": "returnData", "type": "tuple[]"}],
    "stateMutability": "view",
    "type": "function",
}]

# Pre-computed call selectors
_SLOT0_SELECTOR              = Web3.keccak(text="slot0()")[:4]
_BALANCEOF_SELECTOR          = Web3.keccak(text="balanceOf(address)")[:4]

_ZERO_ADDR = "0x0000000000000000000000000000000000000000"

# ── v17: Non-UniV3 LST pool monitoring ────────────────────────────────────────
# Aerodrome SlipStream pools (Phase 7, 2026-08-12: was Camelot/Algebra, never deployed
# on Base) — TVL via balanceOf(pool_address). All three verified on-chain via
# Factory(0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A).getPool(tokenA, tokenB, tickSpacing=1)
# + liquidity() > 0 — see config.AERODROME_TICK_SPACING for the same addresses.
_AERODROME_LST_POOLS = {
    "weETH":  ("0xbD3cd0D9d429b41F0a2e1C026552Bd598294d5E0",
               "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A"),  # (pool, weETH token) $599k liq
    "wstETH": ("0x861A2922bE165a5Bd41b1E482B49216b465e1B5F",
               "0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452"),  # (pool, wstETH token) $2.87M liq
    "ezETH":  ("0xDC7EAd706795eDa3FEDa08Ad519d9452BAdF2C0d",
               "0x2416092f143378750bb29b79eD961ab195CcEea5"),  # (pool, ezETH token) dust liq (LT=0.001)
}

# Fluid LST pools — DISABLED 2026-08-12 (§7-R P0). _FLUID_LST_POOLS previously held
# leftover Arbitrum pool addresses that resolve to DIFFERENT, unrelated Base pools
# (e.g. the "weETH" address is actually wstETH/ETH). Polling removed entirely rather
# than left present-but-wrong — get_fluid_liq_available() callers (profit_simulator)
# no longer exist either (Fluid venue removed from venue selection).

# WETH on Base — for Aerodrome WETH-side capacity measurement (v18 fix). Reuses the
# same WETH_ADDRESS constant already imported from config (was a separate hardcoded
# Arbitrum address here pre-Phase-7, never fixed by the fork).
_AERODROME_WETH_ADDR = WETH_ADDRESS

# F9: LST/WETH correlated pairs for oracle-gap arb detection + TVL monitoring.
# Rebuilt 2026-08-05 (Phase 5 continuation) — the addresses below were Arbitrum
# addresses left over from the fork (WETH/wstETH/weETH/rETH/WBTC/tBTC all pointed at
# Arbitrum contracts on a Base RPC — getPool() would silently resolve to "no pool" or
# a wrong contract for every one of these, so this block was non-functional on Base
# despite the Factory address itself being correct). Real Base addresses + fee tiers
# verified via Factory.getPool() (`cast`) + dexpaprika liquidity depth, same method as
# config.py's UNISWAP_FEE_TIERS: wstETH/WETH fee=100 ($97.3k), weETH/WETH fee=100
# ($28.0k). rETH is dropped entirely — no rETH reserve exists on Aave v3 Base
# (COLLATERAL_WHITELIST has no rETH entry), so there is nothing to track.
# Module-level (2026-08-12, §7-R item 4): hoisted out of dex_liquidity_worker() so
# tests/test_pool_address_guard.py can verify these addresses on-chain without
# reimplementing them as a second source of truth.
# (coll_sym, coll_addr, coll_dec, debt_addr, debt_dec, fee, is_primary)
# is_primary=False for ALL correlated LST/WETH pairs — see note below.
_LST_WETH_PAIRS = [
    ("wstETH", "0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452", 18, _AERODROME_WETH_ADDR, 18, 100, False),
    ("weETH",  "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A", 18, _AERODROME_WETH_ADDR, 18, 100, False),
]
# WHY is_primary=False for correlated pairs (wstETH/WETH, weETH/WETH, tBTC/cbBTC):
# The balanceof_tvl handler computes TVL correctly ONLY when token0 is a USD-stable
# (USDC/USDT) or a collateral with a USD spot price in spot_buffer. On Arbitrum, WETH/
# WBTC happened to be token0 for both correlated pairs (lower address than the LST/
# tBTC side), so is_primary=True would have mispriced TVL as token0-balance×2 with
# token0 treated as $1 — hence the conservative is_primary=False.
# ⚠️ NOT RE-VERIFIED for Base's real address ordering (2026-08-05): Base's weETH
# (0x04C0...) sorts BELOW WETH (0x4200...), and Base's tBTC (0x236a...) sorts BELOW
# cbBTC (0xcbB7...) — both the OPPOSITE token0 order from Arbitrum. Whether that flips
# the is_primary conclusion depends on _build_token0_map/the balanceof_tvl handler's
# exact logic (not read in depth this session) — kept at the same conservative
# is_primary=False pending that review, so behavior is unchanged (never worse than
# before), not because the old Arbitrum reasoning has been confirmed to still apply.
# These entries still provide oracle-gap spot price tracking (update_dex_pool_price)
# regardless of is_primary.

# tBTC/cbBTC correlated pair: BTC peg. Rebuilt 2026-08-05 — real Base addresses +
# fee=100 ($24.6k liquidity, deepest of tBTC's pools, verified via cast + dexpaprika;
# was fee=500 Arbitrum-address junk before). is_primary=False — see note above (token0
# order flipped vs Arbitrum, not re-verified). cbBTC is Base's canonical BTC asset
# (config.WBTC_ADDRESS points at it, see that constant's definition).
_TBTC_ADDR = "0x236aa50979D5f3De3Bd1Eeb40E81137F22ab794b"


# ── Low-level helpers ─────────────────────────────────────────────────────────

def _spot_from_sqrt(sqrt_p: int, dec0: int, dec1: int) -> float:
    """price of token1 per token0 in human units from sqrtPriceX96."""
    if sqrt_p == 0:
        return 0.0
    price_raw = (sqrt_p / (2 ** 96)) ** 2
    return price_raw * (10 ** dec0) / (10 ** dec1)


def _encode_balanceof(account: str) -> bytes:
    """Encode balanceOf(account) calldata."""
    return _BALANCEOF_SELECTOR + bytes.fromhex("000000000000000000000000" + account[2:].lower())


def _decode_slot0(return_data: bytes) -> int:
    """Decode slot0() returnData → sqrtPriceX96 (uint160), or 0 on failure."""
    if not return_data or len(return_data) < 32:
        return 0
    try:
        result = _abi_decode(
            ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
            return_data,
        )
        return result[0]
    except Exception:
        return 0


def _decode_balanceof(return_data: bytes) -> int:
    """Decode balanceOf() returnData → uint256, or 0 on failure."""
    if not return_data or len(return_data) < 32:
        return 0
    try:
        return _abi_decode(["uint256"], return_data)[0]
    except Exception:
        return 0


def _build_token0_map(
    pairs: list,
    pool_addresses: dict,
) -> dict:
    """
    Build {(coll_sym, debt_sym, fee): (t0_addr, is_coll_token0, t0_dec)} for all
    resolved pairs. Used by _poll_all_multicall3 to target the correct balanceOf.
    """
    t0_map: dict[tuple, tuple] = {}
    for coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary in pairs:
        key = (coll_sym, debt_sym, fee)
        if not pool_addresses.get(key):
            continue
        is_coll_token0 = int(coll_addr, 16) < int(debt_addr, 16)
        t0_addr = coll_addr if is_coll_token0 else debt_addr
        t0_dec  = coll_dec  if is_coll_token0 else debt_dec
        t0_map[key] = (t0_addr, is_coll_token0, t0_dec)
    return t0_map


# ── Core multicall poll ───────────────────────────────────────────────────────

_BATCH_SIZE = 50  # max sub-calls per aggregate3

def _poll_all_multicall3(
    w3,
    mc3,
    pairs: list,
    pool_addresses: dict,
    token0_map: dict,
    prev_dex_price: dict,
    acquire_cold_slot,
    on_cold_429,
    get_cold_w3,
) -> tuple:
    """
    Batch all slot0 + balanceOf (UniV3 + Aerodrome) into Multicall3 aggregate3 calls
    (≤50 sub-calls each).

    Returns (n_primary_updated, n_total_updated, w3, mc3).
    w3/mc3 may be rotated if a 429 is encountered during batch execution.
    """
    eth_price = get_price("WETH") or 0.0

    calls: list[dict]       = []
    call_index: list[dict]  = []

    # ── UniV3 pairs: slot0 + balanceOf(pool) on token0 ───────────────────────
    for coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary in pairs:
        key = (coll_sym, debt_sym, fee)
        pool_addr = pool_addresses.get(key)
        if not pool_addr:
            continue
        t0_info = token0_map.get(key)
        if not t0_info:
            continue
        t0_addr, is_coll_token0, t0_dec = t0_info

        calls.append({
            "target":       Web3.to_checksum_address(pool_addr),
            "allowFailure": True,
            "callData":     _SLOT0_SELECTOR,
        })
        call_index.append({
            "type": "slot0", "key": key,
            "coll_sym": coll_sym, "debt_sym": debt_sym, "fee": fee,
            "coll_dec": coll_dec, "debt_dec": debt_dec,
            "is_primary": is_primary, "is_coll_token0": is_coll_token0,
        })

        calls.append({
            "target":       Web3.to_checksum_address(t0_addr),
            "allowFailure": True,
            "callData":     _encode_balanceof(pool_addr),
        })
        call_index.append({
            "type": "balanceof_tvl", "key": key,
            "coll_sym": coll_sym, "debt_sym": debt_sym, "fee": fee,
            "is_primary": is_primary, "is_coll_token0": is_coll_token0,
            "t0_dec": t0_dec,
        })

    # ── Aerodrome SlipStream pools: LST token balanceOf + WETH balanceOf ──────
    # v18: measure WETH-side (OUTPUT) not LST-side (INPUT) for accurate capacity.
    for sym, (pool_addr, token_addr) in _AERODROME_LST_POOLS.items():
        calls.append({
            "target":       Web3.to_checksum_address(token_addr),
            "allowFailure": True,
            "callData":     _encode_balanceof(pool_addr),
        })
        call_index.append({"type": "aerodrome_token", "sym": sym})

        calls.append({
            "target":       Web3.to_checksum_address(_AERODROME_WETH_ADDR),
            "allowFailure": True,
            "callData":     _encode_balanceof(pool_addr),
        })
        call_index.append({"type": "aerodrome_weth", "sym": sym})

    if not calls:
        return 0, 0, w3, mc3

    # ── Execute in batches of _BATCH_SIZE sub-calls (D1: 1 cold_slot per batch) ─
    all_results: list = []
    for i in range(0, len(calls), _BATCH_SIZE):
        batch = calls[i : i + _BATCH_SIZE]
        try:
            acquire_cold_slot()
            results = mc3.functions.aggregate3(batch).call()
            all_results.extend(results)
        except Exception as e:
            if on_cold_429(e):
                # D2: rotate w3 and rebuild mc3 (Contract is provider-bound)
                w3  = get_cold_w3()
                mc3 = w3.eth.contract(
                    address=Web3.to_checksum_address(_MULTICALL3_ADDR),
                    abi=_AGGREGATE3_ABI,
                )
            all_results.extend([(False, b"")] * len(batch))

    # ── Decode results and update caches ─────────────────────────────────────
    n_primary_updated = 0
    n_total_updated   = 0
    _LOG_PRICE_DELTA  = 0.005  # log on >0.5% price change

    # slot0 result is needed for the corresponding balanceof_tvl TVL calculation.
    spot_buffer: dict[tuple, float] = {}
    # Aerodrome: buffer token_human+tvl from aerodrome_token for the paired aerodrome_weth log.
    aerodrome_token_buf: dict[str, tuple[float, float]] = {}

    for idx, meta in enumerate(call_index):
        if idx >= len(all_results):
            break
        success, return_data = all_results[idx]
        if not success or not return_data:
            continue

        t = meta["type"]

        if t == "slot0":
            sqrt_p = _decode_slot0(return_data)
            if sqrt_p == 0:
                continue
            key             = meta["key"]
            is_coll_token0  = meta["is_coll_token0"]
            if is_coll_token0:
                spot_usd = _spot_from_sqrt(sqrt_p, meta["coll_dec"], meta["debt_dec"])
            else:
                coll_per_stable = _spot_from_sqrt(sqrt_p, meta["debt_dec"], meta["coll_dec"])
                spot_usd = (1.0 / coll_per_stable) if coll_per_stable > 0 else 0.0
            if spot_usd <= 0:
                continue

            spot_buffer[key] = spot_usd
            update_dex_pool_price(meta["coll_sym"], meta["debt_sym"], meta["fee"], spot_usd)
            if meta["is_primary"]:
                update_dex_spot_price(meta["coll_sym"], spot_usd)
                n_primary_updated += 1
            n_total_updated += 1

            # D6: per-fee-tier key so alt pools don't overwrite primary log state
            prev_px = prev_dex_price.get(key, 0.0)
            if prev_px == 0.0 or abs(spot_usd - prev_px) / prev_px >= _LOG_PRICE_DELTA:
                prev_dex_price[key] = spot_usd

        elif t == "balanceof_tvl":
            key = meta["key"]
            balance  = _decode_balanceof(return_data)
            t0_human = balance / (10 ** meta["t0_dec"])
            if meta["is_coll_token0"]:
                spot_usd = spot_buffer.get(key, 0.0)
                if spot_usd <= 0:
                    continue
                tvl_usd = t0_human * spot_usd * 2
            else:
                tvl_usd = t0_human * 2  # stable balance ≈ USD already
            if tvl_usd > 0:
                update_pool_tvl_by_fee(meta["coll_sym"], meta["debt_sym"], meta["fee"], tvl_usd)
                if meta["is_primary"]:
                    update_pool_tvl(meta["coll_sym"], meta["debt_sym"], tvl_usd)

        elif t == "aerodrome_token":
            sym          = meta["sym"]
            token_bal    = _decode_balanceof(return_data)
            token_human  = token_bal / 1e18
            lst_price    = get_price(sym) or eth_price
            tvl_usd      = token_human * lst_price * 2
            aerodrome_token_buf[sym] = (token_human, tvl_usd)
            if tvl_usd > 0:
                update_aerodrome_liq_tvl(sym, tvl_usd)

        elif t == "aerodrome_weth":
            sym        = meta["sym"]
            weth_bal   = _decode_balanceof(return_data)
            weth_human = weth_bal / 1e18
            weth_usd   = weth_human * eth_price
            if weth_usd > 0:
                update_aerodrome_weth_available(sym, weth_usd)
            token_human, tvl_usd = aerodrome_token_buf.get(sym, (0.0, 0.0))
            print(
                f"[DEX_LIQ] Aerodrome {sym}/WETH TVL=${tvl_usd:,.0f} ({token_human:.2f} {sym})"
                f"  WETH_avail=${weth_usd:,.0f} ({weth_human:.2f} WETH)"
            )

    return n_primary_updated, n_total_updated, w3, mc3


# ── Main worker ───────────────────────────────────────────────────────────────

def dex_liquidity_worker():
    """
    Background worker: updates DEX spot prices and pool TVLs every DEX_LIQUIDITY_POLL_SEC.
    """
    from services.rpc_cold_pool import get_cold_w3, on_cold_429, acquire_cold_slot
    w3 = get_cold_w3()

    factory = w3.eth.contract(
        address=Web3.to_checksum_address(_FACTORY_ADDR),
        abi=_FACTORY_ABI,
    )

    print(f"[DEX_LIQ] worker started — pool refresh every {DEX_LIQUIDITY_POLL_SEC}s")

    # ── Build monitoring pairs (collateral / stable debt only) ───────────────
    _STABLE_DEBTS = {"USDC", "USDT"}

    # (coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary)
    pairs: list[tuple] = []
    seen_pairs: set[tuple] = set()  # (coll_sym, debt_sym, fee) — dedup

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
            if key not in seen_pairs:
                seen_pairs.add(key)
                pairs.append((coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, True))

    # Alt fee tier pools for cross-pool arb detection.
    _coll_by_sym: dict[str, tuple[str, int]] = {
        info["symbol"]: (addr, info["decimals"])
        for addr, info in COLLATERAL_WHITELIST.items()
    }
    _debt_by_sym: dict[str, tuple[str, int]] = {
        info["symbol"]: (addr, info["decimals"])
        for addr, info in DEBT_TOKENS.items()
    }
    for (coll_sym, debt_sym), alt_fee in BACKRUN_ALT_SELL_FEE.items():
        key = (coll_sym, debt_sym, alt_fee)
        if key in seen_pairs:
            continue
        coll_info_t = _coll_by_sym.get(coll_sym)
        debt_info_t = _debt_by_sym.get(debt_sym)
        if not coll_info_t or not debt_info_t:
            continue
        coll_addr, coll_dec = coll_info_t
        debt_addr, debt_dec = debt_info_t
        seen_pairs.add(key)
        pairs.append((coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, alt_fee, False))

    # F9: LST/WETH correlated pairs (see module-level _LST_WETH_PAIRS for the address
    # provenance note) for oracle-gap arb detection + TVL monitoring.
    for coll_sym, coll_addr, coll_dec, debt_addr, debt_dec, fee, is_primary in _LST_WETH_PAIRS:
        key = (coll_sym, "WETH", fee)
        if key not in seen_pairs:
            seen_pairs.add(key)
            pairs.append((coll_sym, "WETH", coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary))

    # tBTC/cbBTC correlated pair: BTC peg (see module-level _TBTC_ADDR for provenance).
    _WBTC_ADDR = WBTC_ADDRESS  # cbBTC on Base
    _tbtc_key = ("tBTC", "WBTC", 100)
    if _tbtc_key not in seen_pairs:
        seen_pairs.add(_tbtc_key)
        pairs.append(("tBTC", "WBTC", _TBTC_ADDR, _WBTC_ADDR, 18, 8, 100, False))

    if not pairs:
        print("[DEX_LIQ] no pairs configured — worker idle")
        return

    n_primary = sum(1 for p in pairs if p[7])

    # ── Resolve pool addresses via factory (once on startup) ─────────────────
    pool_addresses: dict[tuple, str | None] = {}

    for coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary in pairs:
        key = (coll_sym, debt_sym, fee)
        try:
            acquire_cold_slot()
            pool_addr = factory.functions.getPool(
                Web3.to_checksum_address(coll_addr),
                Web3.to_checksum_address(debt_addr),
                fee,
            ).call()
            label = "primary" if is_primary else "alt"
            if pool_addr.lower() == _ZERO_ADDR:
                print(f"[DEX_LIQ] no pool: {coll_sym}/{debt_sym} fee={fee} ({label})")
                pool_addresses[key] = None
            else:
                pool_addresses[key] = pool_addr
                print(f"[DEX_LIQ] pool {coll_sym}/{debt_sym} fee={fee} ({label}): {pool_addr[:10]}...")
        except Exception as e:
            print(f"[DEX_LIQ] getPool error {coll_sym}/{debt_sym} fee={fee}: {e}")
            pool_addresses[key] = None

    # Build token0 map for balanceOf targeting (D2: rebuilt on w3 rotation via _poll_all_multicall3)
    token0_map = _build_token0_map(pairs, pool_addresses)

    # Initialize Multicall3 contract (D2: rebuilt inside _poll_all_multicall3 on 429 rotation)
    mc3 = w3.eth.contract(
        address=Web3.to_checksum_address(_MULTICALL3_ADDR),
        abi=_AGGREGATE3_ABI,
    )

    # Track previous DEX spot prices to log only on significant change (D6).
    _prev_dex_price: dict[tuple, float] = {}

    # ── Main polling loop ─────────────────────────────────────────────────────
    # D5: first poll runs immediately (no initial wait).
    _first_run = True

    while not KILL_EVENT.is_set():

        if not _first_run:
            KILL_EVENT.wait(timeout=DEX_LIQUIDITY_POLL_SEC)
        _first_run = False

        if KILL_EVENT.is_set():
            break

        # F5: heartbeat so /workers + supervisor see this worker alive
        _health.heartbeat("dex_liquidity")

        # P2 #31: time the poll body for drift detection
        _iter_start = time.time()

        # Feed current block to sequencer queue estimator
        try:
            blk = w3.eth.block_number
            record_block(blk)
        except Exception:
            pass

        # D3: retry pool resolution for pairs that failed at startup
        _has_unresolved = any(
            pool_addresses.get((p[0], p[1], p[6])) is None for p in pairs
        )
        if _has_unresolved:
            for coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary in pairs:
                key = (coll_sym, debt_sym, fee)
                if pool_addresses.get(key) is not None:
                    continue
                try:
                    acquire_cold_slot()
                    resolved = factory.functions.getPool(
                        Web3.to_checksum_address(coll_addr),
                        Web3.to_checksum_address(debt_addr),
                        fee,
                    ).call()
                    if resolved.lower() != _ZERO_ADDR:
                        pool_addresses[key] = resolved
                        # Update token0_map for the newly resolved pool
                        is_coll_token0 = int(coll_addr, 16) < int(debt_addr, 16)
                        t0_addr = coll_addr if is_coll_token0 else debt_addr
                        t0_dec  = coll_dec  if is_coll_token0 else debt_dec
                        token0_map[key] = (t0_addr, is_coll_token0, t0_dec)
                        print(f"[DEX_LIQ] pool resolved on retry: {coll_sym}/{debt_sym} fee={fee}: {resolved[:10]}...")
                except Exception:
                    pass

        # ── Single multicall3 batch for all pools ─────────────────────────────
        n_primary_updated, n_total_updated, w3, mc3 = _poll_all_multicall3(
            w3, mc3, pairs, pool_addresses, token0_map, _prev_dex_price,
            acquire_cold_slot, on_cold_429, get_cold_w3,
        )

        # D9: log partial / complete failure
        if n_total_updated == 0:
            n_resolved = sum(1 for p in pairs if pool_addresses.get((p[0], p[1], p[6])))
            print(f"[DEX_LIQ] no prices fetched ({n_resolved}/{len(pairs)} pairs resolved)")
        elif n_primary_updated < n_primary // 2:
            print(
                f"[DEX_LIQ] WARNING: partial failure — "
                f"{n_primary_updated}/{n_primary} primary pairs updated"
            )

        # P2 #31: drift detection — body time vs poll interval
        _iter_ms = (time.time() - _iter_start) * 1000.0
        if _iter_ms > DEX_LIQUIDITY_POLL_SEC * 500.0:
            print(
                f"[DEX_LIQ] WARNING: poll body {_iter_ms:.0f}ms "
                f"(>{DEX_LIQUIDITY_POLL_SEC * 500.0:.0f}ms = 50% of {DEX_LIQUIDITY_POLL_SEC}s) "
                f"— TVL drift risk, Gate 2 may read stale _POOL_TVL"
            )
