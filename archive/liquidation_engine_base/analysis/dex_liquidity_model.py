"""
DEX Liquidity Model — estimates pool depth and price impact for Uniswap V3 pairs
on Base.

⚠️ NOT YET REBUILT FOR BASE (Phase 5.4, 2026-08-05): _POOL_TVL below is still 100%
Arbitrum data (keyed by symbols that mostly don't exist on Base's Aave market — see
config.COLLATERAL_WHITELIST/DEBT_TOKENS, rebuilt this session from real on-chain reads).
Left as-is rather than guessed: any pair not in the table already falls back to the
conservative _DEFAULT_TVL=$5M (see get_pool_tvl below), and workers/dex_liquidity_worker.py
(whose Uniswap V3 Factory address WAS fixed this session, see config.py history) overwrites
these entries with real live TVL every 60s during actual operation — so this static table is
only a cold-start seed, not something that silently drives real decisions long-term. A
proper Base rebuild means picking real Base pairs from the whitelist and seeding them with
observed pool reserves, same research this file's own Arbitrum comments describe doing
originally (see e.g. the rETH/weETH entries below citing specific $ TVL figures) — not
attempted here, same scope note as config.UNISWAP_FEE_TIERS.

Used by the backrun arbitrage engine to estimate:
  1. How much our liquidation sell moves the pool price (price_impact).
  2. Whether that deviation is large enough to arb profitably.

IMPORTANT: These are static TVL approximations, not live on-chain reads.
  - Accuracy: sufficient for filtering $5–$500 opportunities.
  - For large opportunities (>$500 est. profit), live pool state should be fetched.
  - Actual in-range liquidity varies with price; estimates are conservative.

Price impact model: constant-product approximation
  impact = trade_size / (pool_depth + trade_size)
  where pool_depth ≈ pool_tvl × 0.5 (half the TVL is in each token at fair price).

Fixes applied (Audit #46):
  D4 — _dex_spot_cache stores (price, timestamp); get_dex_spot_price() returns None if >120s stale
  D7 — update_pool_tvl() uses _tvl_lock for atomic two-write sequence
"""

import threading
import time

# ── Approximate Uniswap V3 in-range TVL (Arbitrum One) ────────────────────────
# Conservative estimates based on historical pool data.
# (collateral_symbol, debt_symbol) → estimated active TVL in USD
_POOL_TVL: dict[tuple[str, str], float] = {
    # WETH pools
    ("WETH",   "USDC"):   80_000_000,   # dominant WETH/USDC 0.05% pool
    ("WETH",   "USDC.e"): 20_000_000,   # legacy USDC.e pool
    ("WETH",   "USDT"):   15_000_000,
    ("WETH",   "DAI"):     5_000_000,
    # WBTC pools
    ("WBTC",   "USDC"):   30_000_000,
    ("WBTC",   "USDC.e"): 10_000_000,
    ("WBTC",   "WETH"):   15_000_000,
    ("WBTC",   "USDT"):    8_000_000,
    ("WBTC",   "DAI"):     3_000_000,
    # wstETH: UniV3 fee=100 ($885K total deposits) is the primary pool.
    # Static fallback: real live TVL, updated by dex_liquidity_worker every 60s.
    ("wstETH", "WETH"):      885_000,
    ("wstETH", "USDC"):    8_000_000,
    ("wstETH", "USDC.e"):  5_000_000,
    ("wstETH", "USDT"):    4_000_000,
    ("wstETH", "DAI"):     2_000_000,
    # LINK pools
    ("LINK",   "USDC"):    8_000_000,
    ("LINK",   "WETH"):    4_000_000,
    ("LINK",   "USDC.e"):  3_000_000,
    ("LINK",   "USDT"):    2_000_000,
    # ARB pools
    ("ARB",    "USDC"):   12_000_000,
    ("ARB",    "WETH"):    6_000_000,
    ("ARB",    "USDC.e"):  4_000_000,
    ("ARB",    "USDT"):    2_000_000,
    ("ARB",    "DAI"):     1_000_000,
    # weETH/WETH — ZEROED 2026-08-12 (§7-R P2-3). The old $473k seed was Arbitrum
    # data (UniV3 $400K + Camelot $219K + Fluid $254K, none of which apply on Base:
    # Camelot never deployed here, Fluid is disabled §7-R P0). Real Base capacity is
    # Aerodrome ($599k, tracked live by get_aerodrome_weth_available — a SEPARATE
    # cache from this UniV3-only seed) — this entry only feeds the ~90s cold-start
    # UniV3 fallback in profit_simulator.simulate_profit when the Aerodrome cache is
    # still empty. 0 = fail-closed for that narrow window rather than guessing a
    # Base UniV3 number; updated live by dex_liquidity_worker once real polling starts.
    ("weETH",  "WETH"):            0,
    # rETH — UniV3 fee=500 is the primary pool ($70K). fee=100 pool is only $3.8K (B-4).
    # 2026-06-04: UNISWAP_FEE_TIERS changed rETH/WETH from fee=100 to fee=500 so swap pool
    # matches depth monitoring pool. Seed $70K updated live by dex_liquidity_worker (is_primary=True).
    ("rETH",   "WETH"):       70_000,
    # ezETH/WETH — ZEROED 2026-08-12 (§7-R P2-3), same reasoning as weETH/WETH above:
    # old $70k seed was Arbitrum Camelot+Fluid data, not applicable on Base. LTV=0% on
    # Aave → no new borrow positions, but existing supply-only positions still
    # liquidatable, so this cold-start fallback still matters. 0 = fail-closed.
    ("ezETH",  "WETH"):             0,
    # tBTC/WBTC — BTC peg pair, UniV3 fee=500 on Arbitrum (UNISWAP_FEE_TIERS config.py:707).
    # Conservative seed: $500K. Updated live by dex_liquidity_worker every 60s (is_primary=True).
    # Without this entry get_pool_tvl falls back to _DEFAULT_TVL=$5M → $10M threshold → never shallow.
    ("tBTC",   "WBTC"):      500_000,
}

# Fallback TVL for pairs not in the table
_DEFAULT_TVL = 5_000_000

# D7: lock for atomic two-write updates to _POOL_TVL (fwd + rev key)
_tvl_lock = threading.Lock()

# F4 (WARM P0 #4): staleness-guard for _POOL_TVL.
# _POOL_TVL stores a bare float with no timestamp, so get_pool_tvl() cannot tell a
# fresh live value from one frozen when dex_liquidity_worker died (no heartbeat/respawn,
# WARM P0 #5). Mirror the (value, ts) + age-guard contract already used by _dex_spot_cache:
# stamp the monotonic ts of every LIVE write, and on staleness fall back to the conservative
# static seed instead of the frozen live value (consumers gate on > 0 and can't take None).
_POOL_TVL_TS: dict[tuple[str, str], float] = {}    # (coll, debt) → monotonic ts of last LIVE write
_POOL_TVL_MAX_AGE_SEC = 180.0                       # 3 × DEX_LIQUIDITY_POLL_SEC (spot guard = 120s = 2×)
_POOL_TVL_STATIC = dict(_POOL_TVL)                  # snapshot of seed values before any live write


def get_pool_tvl(collateral_symbol: str, debt_symbol: str) -> float:
    """Return estimated pool TVL. Checks both symbol orderings.

    F4 (WARM P0 #4): if a live value exists but is older than _POOL_TVL_MAX_AGE_SEC
    (dex_liquidity_worker stalled/died), fall back to the conservative static seed
    rather than trusting the frozen live number.

    GATE2 #7 (2026-05-31): read under _tvl_lock — the same lock update_pool_tvl() holds
    for its two-key (value + ts) write — so a concurrent write is never observed
    half-applied (e.g. fresh value but stale ts).
    """
    with _tvl_lock:
        for key in ((collateral_symbol, debt_symbol), (debt_symbol, collateral_symbol)):
            if key in _POOL_TVL:
                ts = _POOL_TVL_TS.get(key)
                if ts is not None and (time.monotonic() - ts) > _POOL_TVL_MAX_AGE_SEC:
                    return _POOL_TVL_STATIC.get(key) or _DEFAULT_TVL
                return _POOL_TVL[key]
    return _DEFAULT_TVL


def estimate_price_impact(trade_size_usd: float, pool_tvl_usd: float) -> float:
    """
    Estimate fractional price impact of selling trade_size_usd into a pool.

    Formula: impact = trade / (depth + trade)
    where depth = pool_tvl × 0.5 (token-side reserve at current price).

    Returns fraction (e.g., 0.002 = 0.2%).
    Note: underestimates impact for concentrated-liquidity pools when
    the trade pushes price out of the current tick range.
    """
    if pool_tvl_usd <= 0 or trade_size_usd <= 0:
        return 0.0
    pool_depth = pool_tvl_usd * 0.5
    return trade_size_usd / (pool_depth + trade_size_usd)


def optimal_trade_size_usd(pool_tvl_usd: float, fee_rate: float, cost_rate: float) -> float:
    """Размер сделки, максимизирующий ПРИБЫЛЬ, а не размер (readiness №7, 2026-08-14).

    Ликвидация продаёт коллатераль в тот же пул, что и оценивает: чем больше режем, тем
    больше валовая маржа, но тем дороже слиппадж. Оптимум есть, и он аналитический — при
    impact(x) = x/(D+x), D = TVL/2:

        P(x) = x·[(1 − fee)·(1 − impact(x)) − cost] = (1−fee)·x·D/(D+x) − cost·x
        dP/dx = 0   →   x* = D · (√((1−fee)/cost) − 1)

    `cost_rate` — то, что мы обязаны вернуть на единицу проданного нотионала: для Morpho
    это 1/LIF (repaidAssets = seizedQuoted/LIF). Если (1−fee) ≤ cost, маршрут убыточен при
    ЛЮБОМ размере → 0.0, и звать его не надо вовсе.

    Почему это важнее константы: при lltv=0.86 (бонус 4.38%) оптимум ≈1.07% TVL, а при
    lltv=0.945 (бонус 1.68%) — ≈0.41% TVL. Одна константа 0.5% одновременно недобирает на
    первом рынке и перебирает на втором. Возвращённое число — ОПТИМУМ МОДЕЛИ; вызывающий
    обязан оставить запас (модель занижает impact на concentrated-liquidity пулах) и свой
    жёсткий потолок."""
    if pool_tvl_usd <= 0 or cost_rate <= 0:
        return 0.0
    gross = 1.0 - fee_rate
    if gross <= cost_rate:
        return 0.0
    depth = pool_tvl_usd * 0.5
    return depth * ((gross / cost_rate) ** 0.5 - 1.0)


def estimate_arb_window_profit(
    collateral_symbol: str,
    debt_symbol: str,
    collateral_sold_usd: float,
    liq_bonus: float = 0.05,
    swap_fee_rate: float = 0.0005,
    flash_fee_rate: float = 0.0009,
) -> dict:
    """
    Estimate profit of an atomic backrun after our liquidation sells collateral_sold_usd.

    Model:
      1. We sell collateral → pool price drops by impact_pct.
      2. Backrun capital = 70% of liq profit (flash loan must be repaid; only profit is free).
      3. Backrun buys arb_capital worth of underpriced collateral on the impacted pool.
      4. Backrun sells it at true price on an alt fee tier pool.
      5. Gross profit = arb_capital × impact_pct × IMPACT_SAFETY.
      6. Costs = arb_capital × 2 × swap_fee (fees on arb capital only, not sell volume).

    Returns:
        impact_pct        — fractional price deviation caused by the liq sell (e.g., 0.003 = 0.3%)
        gross_profit_usd  — pre-fee backrun profit estimate
        net_profit_usd    — after swap fees on arb capital
        pool_tvl_usd      — estimated TVL used
        profitable        — bool: net_profit > 0
    """
    _IMPACT_SAFETY   = 0.55   # mirrors ATOMIC_BACKRUN_IMPACT_SAFETY
    _CAPITAL_FRAC    = 0.50   # mirrors ATOMIC_BACKRUN_CAPITAL_FRACTION (after P1 fix)

    pool_tvl     = get_pool_tvl(collateral_symbol, debt_symbol)
    impact       = estimate_price_impact(collateral_sold_usd, pool_tvl)

    # Arb capital = fraction of liquidation profit available after flash loan repay
    liq_profit   = collateral_sold_usd * liq_bonus - collateral_sold_usd * flash_fee_rate
    arb_capital  = max(liq_profit, 0.0) * _CAPITAL_FRAC

    gross_profit = arb_capital * impact * _IMPACT_SAFETY
    fee_cost     = arb_capital * (2.0 * swap_fee_rate)  # 2 swaps on arb capital
    net_profit   = gross_profit - fee_cost

    return {
        "impact_pct":       impact,
        "gross_profit_usd": gross_profit,
        "net_profit_usd":   net_profit,
        "pool_tvl_usd":     pool_tvl,
        "profitable":       net_profit > 0,
    }


# ── Live DEX spot price cache (updated by dex_liquidity_worker every 60s) ─────
# D4: stores (price_usd, monotonic_timestamp) to enable staleness detection.
# Populated by dex_liquidity_worker (slot0 polling) and uniswap_ws_worker (Swap WS).
# Read by oracle_gap_detector.
_dex_spot_cache: dict[str, tuple[float, float]] = {}  # asset → (price, ts)
_spot_cache_lock = threading.Lock()

# D4: max age before get_dex_spot_price() returns None.
# 120s = 2 polling cycles — guards against worker crash + WS downtime simultaneously.
_SPOT_MAX_AGE_SEC = 120.0


def update_dex_spot_price(asset: str, price_usd: float) -> None:
    """Called by dex_liquidity_worker / uniswap_ws_worker to update live Uniswap V3 spot price."""
    if price_usd <= 0:
        return
    with _spot_cache_lock:
        _dex_spot_cache[asset] = (price_usd, time.monotonic())


def get_dex_spot_price(asset: str) -> float | None:
    """Return last known Uniswap V3 DEX spot price (USD) for asset.

    Returns None if:
      - asset not yet populated (startup cold start)
      - last update was >_SPOT_MAX_AGE_SEC ago (D4 staleness guard)

    Callers (oracle_gap_detector) already check for None — safe to return None.
    """
    entry = _dex_spot_cache.get(asset)
    if entry is None:
        return None
    price, ts = entry
    if time.monotonic() - ts > _SPOT_MAX_AGE_SEC:
        return None  # stale — prevents false oracle-gap alerts
    return price


# ── Per-fee-tier pool price cache ──────────────────────────────────────────────
# Stores (price, monotonic_timestamp) per specific Uniswap V3 pool (asset, debt_symbol, fee).
# Used by oracle_arbitrage_engine and fast_arb_executor.
#
# Key: (coll_sym, debt_sym, fee)  e.g. ("ARB", "USDC", 500) or ("ARB", "USDC", 3000)
# Updated by: dex_liquidity_worker (every 60s) and uniswap_ws_worker (per-swap, ~250ms)
#
# For LST/WETH pairs (wstETH, weETH, rETH fee=100): value is WETH ratio, not USD price.
# Consumers (lst_oracle_arb_detector) use it as ratio — this is intentional.
_dex_pool_price_cache: dict[tuple[str, str, int], tuple[float, float]] = {}  # (price, ts)
_pool_price_lock = threading.Lock()

# P2 #33: max age for WS-sourced spot prices (per-fee + Aerodrome). Beyond this the price is
# treated as stale (None) — covers the uniswap_ws reconnect blind window. Generous enough
# (120s) that healthy operation (per-swap + 60s poll for pooled pairs) never trips it.
_WS_PRICE_MAX_AGE_SEC = 120.0


def update_dex_pool_price(coll_sym: str, debt_sym: str, fee: int, price_usd: float) -> None:
    """Update spot price for a specific Uniswap V3 pool (coll/debt/fee triple)."""
    if price_usd <= 0:
        return
    with _pool_price_lock:
        _dex_pool_price_cache[(coll_sym, debt_sym, fee)] = (price_usd, time.monotonic())


def get_dex_pool_price(coll_sym: str, debt_sym: str, fee: int) -> float | None:
    """Return last known spot price for specific pool, or None if not yet populated.

    P2 #33 (2026-05-30): also return None when the entry is older than _WS_PRICE_MAX_AGE_SEC.
    These prices are fed by uniswap_ws_worker Swap events (and the 60s dex_liquidity poll for
    pooled pairs). On a WS reconnect blind window the WS source goes silent, so without an age
    guard arb engines would compute phantom spreads off a frozen per-fee price. Callers already
    treat None as "skip / not priced", so the stale read is converted to a safe skip.
    """
    entry = _dex_pool_price_cache.get((coll_sym, debt_sym, fee))
    if entry is None:
        return None
    price, ts = entry
    if time.monotonic() - ts > _WS_PRICE_MAX_AGE_SEC:
        return None
    return price


def get_dex_pool_price_with_age(coll_sym: str, debt_sym: str, fee: int) -> tuple[float | None, float]:
    """Return (price, age_seconds) for a specific pool.

    age_seconds == 999.0 when the pool has never been populated.
    Used by fast_arb_executor to reject phantom spreads from stale cache.
    """
    entry = _dex_pool_price_cache.get((coll_sym, debt_sym, fee))
    if entry is None:
        return None, 999.0
    price, ts = entry
    return price, time.monotonic() - ts


# ── Aerodrome SlipStream spot price cache (Phase 7, 2026-08-12: was Camelot/Algebra) ──
# Populated by uniswap_ws_worker when subscribed to Aerodrome SlipStream Swap events.
# Keyed by (coll_sym, debt_sym); tickSpacing is not needed (one pool per pair, see
# config.AERODROME_TICK_SPACING for which).
# P2 #33: store (price, ts). Aerodrome price is WS-ONLY (no 60s poll refreshes it, unlike the
# UniV3 per-fee cache), so without a timestamp a WS reconnect blind window left it stale
# indefinitely.
# get_aerodrome_price() reader removed 2026-08-12 (§7-R P2-10) — zero consumers (same
# write-only pattern the old get_camelot_price had on v3/Arbitrum, not a Base regression).
# update_aerodrome_price() (writer) is kept as-is per review scope — not asked to remove,
# and uniswap_ws_worker.py still calls it.
_aerodrome_price_cache: dict[tuple[str, str], tuple[float, float]] = {}  # (price, ts)
_aerodrome_cache_lock = threading.Lock()


def update_aerodrome_price(coll_sym: str, debt_sym: str, price: float) -> None:
    """Update Aerodrome SlipStream pool spot price from WS Swap event."""
    if price <= 0:
        return
    with _aerodrome_cache_lock:
        _aerodrome_price_cache[(coll_sym, debt_sym)] = (price, time.monotonic())


def update_pool_tvl(collateral_symbol: str, debt_symbol: str, tvl_usd: float) -> None:
    """
    Update pool TVL estimate from live on-chain data (called by dex_liquidity_worker).
    Updates both orderings so get_pool_tvl() works symmetrically.
    D7: uses _tvl_lock to ensure both writes are atomic as a pair.
    """
    if tvl_usd > 0:
        with _tvl_lock:
            _POOL_TVL[(collateral_symbol, debt_symbol)] = tvl_usd
            _POOL_TVL[(debt_symbol, collateral_symbol)] = tvl_usd
            # F4: stamp ts of this LIVE write so get_pool_tvl() can detect staleness.
            _now_ts = time.monotonic()
            _POOL_TVL_TS[(collateral_symbol, debt_symbol)] = _now_ts
            _POOL_TVL_TS[(debt_symbol, collateral_symbol)] = _now_ts
        try:
            from cache.boundary_stats import bump as _bstats_bump
            _bstats_bump("dex_liq_write")
        except Exception:
            pass


# FIX-2026-05-14-BUG-FA-1/FA-5: per-fee-tier TVL cache.
# `_POOL_TVL` above stores ONE number per pair, populated only for the primary fee tier
# by dex_liquidity_worker. fast_arb_executor sizes trades against `get_pool_tvl(...)`,
# which means an ALT fee tier (e.g. ARB/USDC fee=3000) can be 5–20× shallower than the
# primary (fee=500) and we have no way to know. Audit Case Study #9 (TF revert on
# ARB/USDC sell pool) — sell-side ALT pool ran out of USDC under our $2,105 swap because
# sizing used primary TVL.
# Keep both stores: legacy `_POOL_TVL` for callers that don't know the fee tier
# (cascade arbitrage, profit simulator first-leg estimate), and `_POOL_TVL_BY_FEE` for
# precise sizing in fast_arb_executor.
_POOL_TVL_BY_FEE: dict[tuple[str, str, int], float] = {}
# F4 (WARM P0 #4): per-fee-tier TVL has no static seed table (live-only), so its staleness
# rollback is None — which its existing contract already routes to get_pool_tvl() fallback.
_POOL_TVL_BY_FEE_TS: dict[tuple[str, str, int], float] = {}  # (coll, debt, fee) → monotonic ts of last LIVE write


def update_pool_tvl_by_fee(
    collateral_symbol: str, debt_symbol: str, fee: int, tvl_usd: float
) -> None:
    """Record live TVL for a specific (coll, debt, fee) Uniswap V3 pool.
    Symmetric in symbol order. Called by dex_liquidity_worker for EVERY pool it polls
    (primary and ALT), not just primary."""
    if tvl_usd <= 0:
        return
    with _tvl_lock:
        _POOL_TVL_BY_FEE[(collateral_symbol, debt_symbol, fee)] = tvl_usd
        _POOL_TVL_BY_FEE[(debt_symbol, collateral_symbol, fee)] = tvl_usd
        # F4: stamp ts of this LIVE write.
        _now_ts = time.monotonic()
        _POOL_TVL_BY_FEE_TS[(collateral_symbol, debt_symbol, fee)] = _now_ts
        _POOL_TVL_BY_FEE_TS[(debt_symbol, collateral_symbol, fee)] = _now_ts


def get_pool_tvl_by_fee(
    collateral_symbol: str, debt_symbol: str, fee: int
) -> float | None:
    """Return per-fee-tier live TVL, or None if not yet observed. Callers should fall back
    to get_pool_tvl() (aggregate) when None is returned.

    F4 (WARM P0 #4): a live value older than _POOL_TVL_MAX_AGE_SEC (worker stalled/died)
    also returns None, so the caller falls back to get_pool_tvl() (which has its own
    static-seed staleness guard) instead of sizing against a frozen number.
    """
    key = (collateral_symbol, debt_symbol, fee)
    # GATE2 #7: read under _tvl_lock (same lock update_pool_tvl_by_fee writes under).
    with _tvl_lock:
        if key not in _POOL_TVL_BY_FEE:
            return None
        ts = _POOL_TVL_BY_FEE_TS.get(key)
        if ts is not None and (time.monotonic() - ts) > _POOL_TVL_MAX_AGE_SEC:
            return None
        return _POOL_TVL_BY_FEE[key]


# ── Aerodrome SlipStream LST pool TVL cache (v17, was Camelot/Algebra) ────────
# Populated by dex_liquidity_worker via balanceOf(pool) for SlipStream pools.
# Key: collateral_symbol (e.g. "weETH"). Value: TVL in USD.
# Used as fallback before first poll (~90s startup window).
_AERODROME_LIQ_TVL: dict[str, float] = {}
_aerodrome_liq_lock = threading.Lock()


def update_aerodrome_liq_tvl(collateral_symbol: str, tvl_usd: float) -> None:
    """Called by dex_liquidity_worker with live balanceOf-based TVL for the Aerodrome LST pool."""
    if tvl_usd > 0:
        with _aerodrome_liq_lock:
            _AERODROME_LIQ_TVL[collateral_symbol] = tvl_usd


def get_aerodrome_liq_tvl(collateral_symbol: str) -> float:
    """Return last known Aerodrome pool TVL for this LST collateral (USD), or 0 if not yet populated."""
    return _AERODROME_LIQ_TVL.get(collateral_symbol, 0.0)


# ── Aerodrome WETH-side available capacity cache (v18 fix, was Camelot) ──────
# For concentrated-liquidity pools the WETH balance often differs sharply from the LST
# balance — when price drifts, liquidity concentrates on one side. The old "2×LST×price"
# formula measured the INPUT side and underestimated capacity by ~8.5× on the Arbitrum
# Camelot equivalent of this pool (BUG: 2026-05-19_WEETH_CAMELOT_CAPACITY_BUG) — same
# risk applies to any concentrated-liquidity venue, kept the OUTPUT-side design for Aerodrome.
# This cache holds the OUTPUT-side capacity: WETH.balanceOf(pool) × eth_price.
# Falls back to get_aerodrome_liq_tvl() during the first ~90s until the first poll.
_AERODROME_WETH_AVAILABLE: dict[str, float] = {}
_aerodrome_weth_lock = threading.Lock()


def update_aerodrome_weth_available(collateral_symbol: str, weth_usd: float) -> None:
    """Called by dex_liquidity_worker with WETH.balanceOf(aerodrome_pool) × eth_price."""
    if weth_usd > 0:
        with _aerodrome_weth_lock:
            _AERODROME_WETH_AVAILABLE[collateral_symbol] = weth_usd


def get_aerodrome_weth_available(collateral_symbol: str) -> float:
    """Return WETH-side swap capacity for this LST Aerodrome pool (USD), 0 if not yet populated."""
    return _AERODROME_WETH_AVAILABLE.get(collateral_symbol, 0.0)


# ── Fluid DEX available liquidity cache — REMOVED 2026-08-12 (§7-R P0) ────────
# update_fluid_liq_available()/get_fluid_liq_available() used to back the Fluid LST
# venue. Removed along with the venue itself: the pool addresses fed into it were
# leftover Arbitrum ones pointing at unrelated Base pools. See workers/
# dex_liquidity_worker.py and analysis/profit_simulator.py for the same-day removal.
