from config import (
    FLASH_LOAN_FEE_RATE,
    CLOSE_FACTOR,
    MAX_DEBT_USD,
    MIN_DEBT_USD,
    BALANCER_LIQ_ENABLED,
    BALANCER_LIQ_DEBT_ASSETS,
    BALANCER_LIQ_DEBT_V2_ENABLED,
    BALANCER_LIQ_DEBT_V2_ASSETS,
    BALANCER_DEPTH_SAFETY_MARGIN,
    SWAP_OOG_SKIP_DEBT_SYMBOLS,
    SWAP_OOG_LUSD_MAX_DEBT_USD,
    BACKRUN_ALT_SELL_FEE,
    SAME_ASSET_INTERMEDIATE_SYMBOL,
    estimate_slippage_rate,
    estimate_gas_used,
    get_swap_path_info,
    has_verified_swap_route,
)

from cache.price_cache import get_price, get_oracle_price
try:
    from cache.gas_cache import get_gas_price
except ImportError:
    def get_gas_price() -> float:
        return 0.020
from analysis.dex_liquidity_model import (
    get_pool_tvl,
    get_pool_tvl_by_fee,
    get_aerodrome_liq_tvl,
    get_aerodrome_weth_available,
    get_dex_pool_price,
)
from config import _pair_class

# LST symbols that support Aerodrome routing (v17; Fluid leg disabled 2026-08-12, §7-R P0)
# ezETH added (B-11): LTV=0% → no borrow positions, but existing supply-only still liquidatable
# GATE2 #4 (2026-05-31): single source of truth now lives in config (kept next to
# THIN_RESERVE_SYMBOLS / _pair_class correlated-set so they don't drift). Alias preserved.
from config import LST_AERODROME_FLUID_SYMBOLS as _LST_AERODROME_FLUID_SYMBOLS

# Trade must not exceed this fraction of pool depth (depth = TVL × 0.5).
# Above 20% the constant-product curve produces excessive slippage / reverts.
_MAX_TRADE_POOL_DEPTH_FRACTION = 0.20
# Per-pair depth multiplier for correlated pairs.
# Concentrated liquidity at the peg means effective depth >> TVL × 0.5.
# Multiplier reflects fee tier and typical LP range tightness:
#   wstETH/WETH fee=100: very tight peg, extremely concentrated → ×20
#   rETH/WETH fee=500: correlated but fee=500 LPs provide wider range → ×10
#   tBTC/WBTC fee=500: BTC peg, moderate concentration → ×5
#   reverse pairs (WETH/wstETH etc.): same as forward (symmetric liquidity)
#   fallback for unlisted correlated pairs: ×2 (conservative)
_CORR_DEPTH_MULT: dict[tuple[str, str], float] = {
    ("wstETH", "WETH"): 20.0,
    ("WETH", "wstETH"): 20.0,
    ("weETH",  "WETH"): 20.0,   # Aerodrome+Fluid path — this branch not reached for weETH
    ("WETH",  "weETH"): 20.0,
    ("rETH",   "WETH"): 10.0,   # fee=500, less concentrated than wstETH fee=100
    ("WETH",   "rETH"): 10.0,
    ("tBTC",   "WBTC"):  5.0,
    ("WBTC",   "tBTC"):  5.0,
    ("WETH",   "WBTC"):  1.0,   # not a true peg pair; major pool, no concentration bonus
    ("WBTC",   "WETH"):  1.0,
}
_CORRELATED_DEPTH_MULTIPLIER = 20.0  # legacy fallback — do not use for new code

# UniV3 fee tiers for corr pairs — needed to look up live spot price from dex_liquidity_model.
# update_dex_pool_price stores (coll_sym, debt_sym, fee) → coll_price_in_debt_units.
_CORR_POOL_FEE: dict[tuple[str, str], int] = {
    ("wstETH", "WETH"): 100,
    ("WETH", "wstETH"): 100,
    ("rETH",   "WETH"): 500,
    ("WETH",   "rETH"): 500,
    ("tBTC",   "WBTC"): 500,
    ("WBTC",   "tBTC"): 500,
}

# Throttle: log depeg warning once per (pair, severity) per 60s.
_depeg_log_ts: dict[str, float] = {}


def _corr_depth_mult(collateral_sym: str, first_leg: str) -> float:
    """Return per-pair depth multiplier for correlated pool depth estimation.

    Dynamically scales down the static multiplier when the DEX spot price
    deviates from the Chainlink oracle ratio — a depeg signal that concentrated-
    range LPs may have withdrawn their liquidity from the active tick range.

    Scale: deviation=0% → full static mult; deviation≥2% → ×1 (no bonus).
    Falls back to static when live data is unavailable (cold start, poll lag).
    """
    static_mult = _CORR_DEPTH_MULT.get(
        (collateral_sym, first_leg),
        _CORR_DEPTH_MULT.get((first_leg, collateral_sym), 2.0),
    )

    fee = _CORR_POOL_FEE.get((collateral_sym, first_leg))
    if fee is None:
        return static_mult   # pair not in corr fee map → static only

    try:
        # spot_ratio: coll price in debt units from UniV3 slot0 (updated every 60s)
        spot_ratio  = get_dex_pool_price(collateral_sym, first_leg, fee)
        oracle_coll = get_oracle_price(collateral_sym)
        oracle_debt = get_oracle_price(first_leg)

        if not (spot_ratio and oracle_coll and oracle_debt and oracle_debt > 0):
            return static_mult   # any data missing → static fallback

        oracle_ratio = oracle_coll / oracle_debt
        if oracle_ratio <= 0:
            return static_mult

        deviation = abs(spot_ratio - oracle_ratio) / oracle_ratio

        # Full collapse at 2% deviation. Below that: linear scale.
        _DEPEG_FULL = 0.020
        if deviation >= _DEPEG_FULL:
            dyn_mult = 1.0
        else:
            scale    = 1.0 - (deviation / _DEPEG_FULL)
            dyn_mult = max(1.0, 1.0 + (static_mult - 1.0) * scale)

        # Log when deviation is significant (>0.5%) — once per 60s per pair.
        if deviation > 0.005:
            import time as _time
            _key = f"{collateral_sym}/{first_leg}"
            _now = _time.monotonic()
            if _now - _depeg_log_ts.get(_key, 0.0) > 60.0:
                _depeg_log_ts[_key] = _now
                print(
                    f"[CORR_DEPTH] {_key} depeg={deviation*100:.2f}% "
                    f"spot={spot_ratio:.5f} oracle={oracle_ratio:.5f} "
                    f"mult: {static_mult:.0f}→{dyn_mult:.1f}"
                )

        return dyn_mult

    except Exception:
        return static_mult   # never break simulation on depth-mult error


# Aerodrome V3 and Fluid use dynamic fees; for LST/WETH pairs the effective fee is
# well below UniV3 fee=3000 (0.3%). Using 0.05% is conservative but realistic.
# Without this override, weETH/wstETH profit was understated by ~0.25% (e.g. $262 on $105k).
_AERODROME_LST_SWAP_FEE_RATE = 0.0005  # 0.05%


def fire_swap_capacity_usd(
    collateral_sym: str, debt_sym: str, multihop: bool = False
) -> float | None:
    """Max collateral-swap USD the routing can absorb at CURRENT pool depth, computed with
    the SAME depth model that simulate_profit() uses to gate `pool_too_shallow`.

    Purpose (GATE2 P0 fix, 2026-05-31): the sniper fire-time depth recheck (GATE 2
    POOL_PRE_FIRE) previously applied a flat static fraction (POOL_PRE_FIRE_FRACTION_*)
    to get_pool_tvl(). For LST/correlated pairs that made the fire-time threshold 20-40×
    STRICTER than the decision-time model that already approved the position, and for LST
    pairs get_pool_tvl() is permanently static (is_primary=False → update_pool_tvl never
    called) — so the gate could neither see live Aerodrome/Fluid capacity nor stay consistent.
    This helper lets GATE 2 reuse the decision-time capacity directly.

    Returns:
      - LST_AERODROME_FLUID collateral: live Aerodrome WETH-out capacity × 0.98 (Fluid venue
        disabled 2026-08-12, §7-R P0 — see profit_simulator.simulate_profit) (falls back to
        correlated-aware static UniV3 seed only until the caches populate).
      - correlated pair (per config._pair_class): UniV3 TVL × 0.5 × CORRELATED_MULT × MAX_FRAC.
      - plain (major/volatile/multihop) pair: None → caller keeps its legacy flat-fraction
        check on (live) UniV3 TVL, which is correct for those deep pools.
    """
    first_leg = "WETH" if multihop else debt_sym
    if collateral_sym in _LST_AERODROME_FLUID_SYMBOLS:
        _aero = get_aerodrome_weth_available(collateral_sym) or get_aerodrome_liq_tvl(collateral_sym)
        _cap = _aero * 0.98   # mirror simulate_profit safety margin
        if _cap > 0:
            return _cap
        # Caches not yet populated (~90s startup) → conservative static seed, correlated-aware.
        _tvl = get_pool_tvl(collateral_sym, first_leg)
        return _tvl * 0.5 * _corr_depth_mult(collateral_sym, first_leg) * _MAX_TRADE_POOL_DEPTH_FRACTION
    if _pair_class(collateral_sym, first_leg) == "correlated":
        _tvl = get_pool_tvl(collateral_sym, first_leg)
        return _tvl * 0.5 * _corr_depth_mult(collateral_sym, first_leg) * _MAX_TRADE_POOL_DEPTH_FRACTION
    return None


def simulate_profit(liq_pair: dict) -> dict:
    """
    Simulate liquidation P&L.

    liq_pair must contain:
        debt_balance_usd  — total debt of the borrower in USD
        liq_bonus         — liquidation bonus fraction (e.g., 0.05)
        collateral_symbol — e.g., "WETH"
        debt_symbol       — e.g., "USDC"

    Returns:
        expected_profit_usd, pgr, gas_cost_usd, debt_to_cover_usd,
        collateral_received_usd, flash_loan_fee_usd, swap_fee_usd, slippage_usd
    """

    eth_price_usd = get_price("WETH") or 0
    gas_price_gwei = get_gas_price() or 0.020  # Arbitrum min fallback

    # FIX-AAVE-V33-DUST (2026-05-23): respect Aave V3.3 close factor + dust rules.
    # When total_debt < $2000 OR HF < 0.95, Aave only accepts 100% liquidation.
    # 50% on a $996 position would leave $498 < MIN_LEFTOVER_BASE ($1000) → MustNotLeaveDust revert.
    from analysis.aave_close_factor import compute_debt_to_cover_usd as _compute_dtc
    debt_to_cover_usd = _compute_dtc(
        total_debt_usd=liq_pair["debt_balance_usd"],
        max_debt_cap_usd=MAX_DEBT_USD,
        health_factor=liq_pair.get("health_factor"),
        total_collateral_usd=liq_pair.get("collateral_balance_usd"),
    )

    liq_bonus = liq_pair["liq_bonus"]

    # BUG-SWAP-OOG (2026-05-23): skip debt symbols whose Uniswap V3 swap path OOGs.
    # LUSD/USDC pool has extremely fragmented ticks → ~450k gas at $997 swap,
    # pushing total TX past 1.2M gas limit.
    # FIX-2026-06-26: LUSD re-enabled via TRIPLE_HOP_PATHS for micro positions.
    # SWAP_OOG_SKIP_DEBT_SYMBOLS is now empty; LUSD is gated by amount below.
    _debt_sym_check = liq_pair.get("debt_symbol", "")
    _oog_skip = _debt_sym_check in SWAP_OOG_SKIP_DEBT_SYMBOLS
    if not _oog_skip and _debt_sym_check == "LUSD":
        _oog_skip = debt_to_cover_usd > SWAP_OOG_LUSD_MAX_DEBT_USD
    if _oog_skip:
        return {
            "expected_profit_usd":     -999_999.0,
            "pgr":                     0.0,
            "gas_cost_usd":            0.0,
            "debt_to_cover_usd":       debt_to_cover_usd,
            "collateral_received_usd": 0.0,
            "flash_loan_fee_usd":      0.0,
            "swap_fee_usd":            0.0,
            "slippage_usd":            0.0,
            "gross_profit_usd":        0.0,
            "use_balancer_flash":      False,
            "pool_too_shallow":        True,
            "pool_tvl_usd":            0.0,
            "swap_venue":              "oog_skip",
            "aero_max_usd":         0.0,
        }

    collateral_received_usd = debt_to_cover_usd * (1 + liq_bonus)
    gross_profit_usd        = collateral_received_usd - debt_to_cover_usd

    # v15: use 0% Balancer flash fee when debt asset is supported by liquidateBalancerDebt().
    # v12 (BALANCER_LIQ_ENABLED) is disabled (BAL#528); v15 (BALANCER_LIQ_DEBT_V2_ENABLED) is active.
    _debt_sym = liq_pair.get("debt_symbol", "")
    _use_balancer = (
        (BALANCER_LIQ_DEBT_V2_ENABLED and _debt_sym in BALANCER_LIQ_DEBT_V2_ASSETS)
        or (BALANCER_LIQ_ENABLED and _debt_sym in BALANCER_LIQ_DEBT_ASSETS)
    )
    # FIX-5 (2026-05-23, BUG-AUDIT-D): pre-check Balancer Vault depth.
    # PROLIV 2026-05-22 19:31:18 — $418.68 WETH/USDC reverted BAL#528 because
    # competing bots drained Balancer USDC during cascade. If cache says depth
    # is insufficient (or missing), fall back to Aave FL (0.09% fee).
    if _use_balancer:
        try:
            from cache.balancer_depth import has_sufficient as _bal_has
            if not _bal_has(_debt_sym, debt_to_cover_usd, safety_margin=BALANCER_DEPTH_SAFETY_MARGIN):
                _use_balancer = False
        except Exception:
            # Cache not available — keep _use_balancer as-is (conservative; default still works)
            pass
    flash_loan_fee_usd = 0.0 if _use_balancer else debt_to_cover_usd * FLASH_LOAN_FEE_RATE

    path_info     = get_swap_path_info(liq_pair["collateral_symbol"], liq_pair["debt_symbol"])
    swap_fee_usd  = collateral_received_usd * path_info["fee_rate"]

    collateral_sym = liq_pair["collateral_symbol"]
    debt_sym       = liq_pair["debt_symbol"]

    # Phase 5 §5.7: get_swap_path_info() silently fakes a fee=3000 pool for any pair
    # missing a real TRIPLE_HOP_PATHS/MULTI_HOP_PATHS/UNISWAP_FEE_TIERS entry — it never
    # signals "no route". Aave-side equivalent of morpho_adapter.has_swap_route(); used
    # below to stop trusting get_pool_tvl()'s $5M cold-start default for a pool that may
    # not exist (e.g. LBTC, whose only real liquidity is on Aerodrome, not Uniswap V3).
    _has_real_swap_route = has_verified_swap_route(collateral_sym, debt_sym)

    slippage_rate = estimate_slippage_rate(debt_to_cover_usd, collateral_sym, debt_sym)
    slippage_usd  = collateral_received_usd * slippage_rate

    gas_estimate = estimate_gas_used(collateral_sym, debt_sym)
    gas_cost_eth = gas_price_gwei * 1e-9 * gas_estimate
    gas_cost_usd = gas_cost_eth * eth_price_usd if eth_price_usd else 0

    # ── Pool liquidity pre-check (zero-latency: cached TVL dict lookup) ──────
    # For multi-hop paths the bottleneck is the first leg (collateral → WETH).
    # All current MULTI_HOP_PATHS use WETH as intermediate, so check coll/WETH.
    _first_leg_debt = "WETH" if path_info["multihop"] else debt_sym
    # FIX-5.1: same-asset round-trip (coll→X→coll) — первая нога идёт в промежуточный
    # токен (USDC/USDT), а не в WETH; depth-чек по реальному пулу первой ноги.
    if collateral_sym == debt_sym:
        _first_leg_debt = SAME_ASSET_INTERMEDIATE_SYMBOL.get(collateral_sym, "WETH")

    # v17: LST symbols (weETH) use Aerodrome venue routing instead of the single UniV3
    # pool check. Fluid was a second LST venue (native ETH swap) but is DISABLED
    # (2026-08-12, §7-R P0) — its pool addresses were leftover Arbitrum ones pointing at
    # unrelated Base pools (would revert on-chain). Venue selection now: Aerodrome first
    # (lower gas), then UniV3 fallback (existing path).
    swap_venue = "uniswap"
    pool_too_shallow = False
    _alt_fee_tier = None  # BOTTLENECK-POST-6: set when alt fee tier pool used as fallback
    # Partial liquidation: max collateral receivable within pool depth limits.
    # Non-zero only when pool_too_shallow and capacity > 0. Used below.
    _aero_max = _max_partial_coll_usd = 0.0
    # FIX-5.2: True когда _max_partial_coll_usd взят из UniV3-fallback ветки LST
    # (Aerodrome кэш пуст) — partial должен идти venue="uniswap" с UniV3-fee.
    _partial_univ3 = False

    if collateral_sym in _LST_AERODROME_FLUID_SYMBOLS:
        # v18 fix: use WETH OUTPUT capacity, fall back to LST TVL if not yet populated (~90s startup)
        _aero_max = get_aerodrome_weth_available(collateral_sym) or get_aerodrome_liq_tvl(collateral_sym)
        _univ3_tvl   = get_pool_tvl(collateral_sym, _first_leg_debt)  # for combined reporting only

        if _aero_max > 0 and collateral_received_usd <= _aero_max:
            swap_venue       = "aerodrome"
            pool_too_shallow = False
        else:
            # BUG-4 fix: cold start (or drained Aerodrome) → fall back to UniV3.
            # Aerodrome cache populates every 60s; first 60-180s after restart it is 0
            # even when UniV3 has $473k–$885k TVL. Original code set pool_too_shallow=True
            # immediately, blocking all LST positions for up to 3 cache cycles after restart.
            if _aero_max == 0 and _univ3_tvl > 0 and _has_real_swap_route:
                # FIX-5.2 (аудит пролива, кейс кита $40k weETH/WETH): корреляционный
                # depth-множитель — зеркало fire_swap_capacity_usd (GATE 2 использует
                # `_tvl * 0.5 * _corr_depth_mult * frac` для того же сценария «LST,
                # Aerodrome кэш пуст»). Без множителя depth для weETH/WETH
                # (TVL $473k) = $47k → partial резался в 20 раз против реальной
                # ёмкости концентрированной у пега ликвидности.
                _univ3_mult = (
                    _corr_depth_mult(collateral_sym, _first_leg_debt)
                    if _pair_class(collateral_sym, _first_leg_debt) == "correlated" else 1.0
                )
                _univ3_depth = _univ3_tvl * 0.5 * _univ3_mult * _MAX_TRADE_POOL_DEPTH_FRACTION
                if collateral_received_usd <= _univ3_depth:
                    swap_venue       = "uniswap"
                    pool_too_shallow = False
                else:
                    swap_venue       = "shallow"
                    pool_too_shallow = True
                    _max_partial_coll_usd = _univ3_depth
                    _partial_univ3 = True
            else:
                swap_venue       = "shallow"
                pool_too_shallow = True
                _max_partial_coll_usd = _aero_max * 0.98

        _pool_tvl = _aero_max + _univ3_tvl  # combined for reporting
        # Aerodrome fee is much lower than the UniV3 fee=3000 encoded in fee_rate
        # for weETH (0.3%) — override swap_fee_usd now that venue is known.
        if swap_venue == "aerodrome":
            swap_fee_usd = collateral_received_usd * _AERODROME_LST_SWAP_FEE_RATE
    else:
        if _has_real_swap_route:
            _pool_tvl = get_pool_tvl(collateral_sym, _first_leg_debt)
            _depth_multiplier = _corr_depth_mult(collateral_sym, _first_leg_debt) if _pair_class(collateral_sym, _first_leg_debt) == "correlated" else 1.0
            _pool_depth = _pool_tvl * 0.5 * _depth_multiplier
            pool_too_shallow = collateral_received_usd > _pool_depth * _MAX_TRADE_POOL_DEPTH_FRACTION
            if pool_too_shallow:
                _max_partial_coll_usd = _pool_depth * _MAX_TRADE_POOL_DEPTH_FRACTION
        else:
            # No verified fee-tier/multi-hop entry — get_pool_tvl() would return its
            # $5M cold-start default for a pair it has never seen, not the true (possibly
            # zero) depth. Treat as shallow; BACKRUN_ALT_SELL_FEE below is a separate,
            # independently-verified fallback pool and can still rescue this pair.
            _pool_tvl = 0.0
            pool_too_shallow = True
            _max_partial_coll_usd = 0.0

        # BOTTLENECK-POST-6: when primary Uniswap V3 pool is too shallow (e.g., WETH/USDC 0.05%
        # drained by competitors during cascade), check alt fee tier from BACKRUN_ALT_SELL_FEE.
        # Only for direct pools (multihop first-leg handled separately by _first_leg_debt routing).
        # If alt pool has sufficient depth: unlock position for execution via alt tier path.
        if pool_too_shallow and not path_info["multihop"]:
            _alt_fee = BACKRUN_ALT_SELL_FEE.get((collateral_sym, _first_leg_debt))
            if _alt_fee:
                _alt_tvl = get_pool_tvl_by_fee(collateral_sym, _first_leg_debt, _alt_fee)
                if _alt_tvl:
                    _alt_depth = _alt_tvl * 0.5 * _depth_multiplier
                    if collateral_received_usd <= _alt_depth * _MAX_TRADE_POOL_DEPTH_FRACTION:
                        pool_too_shallow = False
                        _max_partial_coll_usd = 0.0
                        _pool_tvl = _alt_tvl
                        _alt_fee_tier = _alt_fee
                        swap_fee_usd = collateral_received_usd * (_alt_fee / 1_000_000)

    # Partial liquidation: if full trade is too large for the pool but a smaller
    # amount fits and is still profitable, prefer partial over complete skip.
    # The contract liquidate() accepts any _amount — no contract changes needed.
    _partial_liq = False
    if pool_too_shallow and _max_partial_coll_usd > 0:
        _partial_dtc = _max_partial_coll_usd / (1.0 + liq_bonus)
        if _partial_dtc >= MIN_DEBT_USD:
            _total_debt = liq_pair["debt_balance_usd"]
            # FIX-5.2: decision_worker передаёт HF только ключом "health_factor"
            # (breakdown — обоими). Без fallback дефолт 1.0 разрешал partial для
            # HF<0.95 позиций (Aave V3.3: обязательная 100% ликвидация → revert).
            _est_hf = liq_pair.get("estimated_hf") or liq_pair.get("health_factor") or 1.0
            # Aave V3.3: HF < 0.95 → mandatory 100% liquidation, partial reverts.
            # MustNotLeaveDust: remaining debt after partial < $1000 → revert.
            _remaining_debt = _total_debt - _partial_dtc
            _partial_allowed = (
                _est_hf >= 0.95
                and (_partial_dtc >= _total_debt or _remaining_debt >= 1000.0)
            )
            if _partial_allowed:
                _p_coll  = _max_partial_coll_usd
                _p_gross = _p_coll - _partial_dtc
                # Re-check Balancer depth with the smaller amount (may now qualify).
                _p_use_bal = (
                    (BALANCER_LIQ_DEBT_V2_ENABLED and _debt_sym in BALANCER_LIQ_DEBT_V2_ASSETS)
                    or (BALANCER_LIQ_ENABLED and _debt_sym in BALANCER_LIQ_DEBT_ASSETS)
                )
                if _p_use_bal:
                    try:
                        from cache.balancer_depth import has_sufficient as _bh
                        if not _bh(_debt_sym, _partial_dtc, safety_margin=BALANCER_DEPTH_SAFETY_MARGIN):
                            _p_use_bal = False
                    except Exception:
                        pass
                _p_fl   = 0.0 if _p_use_bal else _partial_dtc * FLASH_LOAN_FEE_RATE
                # FIX-5.2: UniV3-fallback partial (LST, Aerodrome/Fluid пусты) платит
                # UniV3-fee из path_info, а не Aerodrome 0.05%.
                _p_swap = _p_coll * (
                    _AERODROME_LST_SWAP_FEE_RATE
                    if (collateral_sym in _LST_AERODROME_FLUID_SYMBOLS and not _partial_univ3)
                    else ((_alt_fee_tier / 1_000_000) if _alt_fee_tier else path_info["fee_rate"])
                )
                _p_slip = _p_coll * estimate_slippage_rate(_partial_dtc, collateral_sym, debt_sym)
                _p_profit = _p_gross - _p_fl - _p_swap - _p_slip - gas_cost_usd
                if _p_profit > 0:
                    _partial_liq            = True
                    pool_too_shallow        = False
                    debt_to_cover_usd       = _partial_dtc
                    collateral_received_usd = _p_coll
                    gross_profit_usd        = _p_gross
                    _use_balancer           = _p_use_bal
                    flash_loan_fee_usd      = _p_fl
                    swap_fee_usd            = _p_swap
                    slippage_usd            = _p_slip
                    if collateral_sym in _LST_AERODROME_FLUID_SYMBOLS:
                        # FIX-5.2: источник partial-ёмкости — UniV3-fallback → venue
                        # "uniswap" (раньше падал в "split" с aero_max=0). Fluid disabled
                        # (§7-R P0) — the only other possibility here is "aerodrome".
                        swap_venue = "uniswap" if _partial_univ3 else "aerodrome"

    if pool_too_shallow:
        expected_profit_usd = -999_999.0
        pgr = 0.0
    else:
        expected_profit_usd = (
            gross_profit_usd
            - flash_loan_fee_usd
            - swap_fee_usd
            - slippage_usd
            - gas_cost_usd
        )
        pgr = expected_profit_usd / gas_cost_usd if gas_cost_usd > 0 else 0

    return {
        "expected_profit_usd":     expected_profit_usd,
        "pgr":                     pgr,
        "gas_cost_usd":            gas_cost_usd,
        "debt_to_cover_usd":       debt_to_cover_usd,
        "collateral_received_usd": collateral_received_usd,
        "flash_loan_fee_usd":      flash_loan_fee_usd,
        "swap_fee_usd":            swap_fee_usd,
        "slippage_usd":            slippage_usd,
        "gross_profit_usd":        gross_profit_usd,
        "use_balancer_flash":      _use_balancer,
        "pool_too_shallow":        pool_too_shallow,
        "pool_tvl_usd":            _pool_tvl,
        "swap_venue":              swap_venue,
        # B-12: aerodrome capacity (USD) for split routing — used by decision_worker to
        # compute aeroAmount (Wei) when swap_venue == "split".
        "aero_max_usd":         _aero_max if collateral_sym in _LST_AERODROME_FLUID_SYMBOLS else 0.0,
        # BOTTLENECK-POST-6: non-None when alt fee tier pool was used because primary was too shallow.
        # position_breakdown_worker uses this to encode the correct swap_path (alt fee tier, direct).
        "swap_fee_tier":           _alt_fee_tier,
        # True when full close-factor amount exceeded pool depth and a smaller profitable
        # amount was substituted. debt_to_cover_usd is already overridden to the partial amount.
        "partial_liquidation":     _partial_liq,
    }
