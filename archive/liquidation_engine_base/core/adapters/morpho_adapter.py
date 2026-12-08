"""
MorphoAdapter — protocol adapter #3 (Phase C, 2026-07-20).

Morpho Blue on Base. Like Compound (adapter #2), Morpho is implemented from
scratch against the four ProtocolAdapter seams, REUSING the protocol-agnostic hot path
(sniper broadcast, wallet/nonce, kill-switch, RPC pools). The read
model + calldata are ported from the battle-tested v2 code
(liquidation_engine_v2/protocols/morpho_adapter.py) — as CODE only, there is NO runtime
link to v2.

Discovery/refresh is an ISOLATED feeder (Option B, like Compound) that writes Morpho
positions into a DEDICATED morpho_watchlist / morpho_record_cache — the live Aave
borrowers_queue/breakdown and the Compound feeder are NOT touched (Invariants #1/#2/#3
in docs/miltiprotocols/2026-07-19_PHASE_C_MORPHO_BLUE_PLAN.md).

What is PRINCIPALLY different from Aave/Compound (see plan §3):
  • Oracle is PER-MARKET (marketParams.oracle.price() × 1e36), not the shared Chainlink
    the engine already streams → the trigger gate reads the market's own oracle.
  • Markets are tuples keyed by marketId = keccak(MarketParams); one collateral can live
    in several markets → calldata must match BOTH collateral AND loan token.
  • No isLiquidatable() view → on-chain confirm = recompute HF from position/market/oracle.

Status (2026-08-12): all four seams are fully implemented and wired, not a scaffold —
try_execute dispatches to workers.morpho_gate.try_execute_morpho, and "morpho" is the
live SUPPORTED_PROTOCOLS entry (config.py) with Aave/Compound currently disabled by
user decision (revisit later), not by any remaining gap in this adapter.

Target contract: config.PROTOCOL_CONTRACTS["morpho"] → FlashLiquidatorProtocol v4 at
0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE (Base mainnet, deployed 2026-08-14, verified
byte-for-byte against the compiled artifact via eth_getCode — every differing byte is an
immutable constructor arg). Two swap venues:
  OP=8  liquidateMorpho          — collateral sold on Uniswap V3
  OP=11 liquidateMorphoAerodrome — collateral sold on Aerodrome SlipStream (+ optional
        Uniswap tail), which is where Base's real depth lives for LST/BTC-wrapper
        collateral, and the ONLY venue for LBTC.
plan_liquidation picks between them on expected profit, not on depth (config.
swap_route_candidates). Real fire is gated only by config.SNIPER_DRY_RUN.
"""

from __future__ import annotations

import time

from web3 import Web3

import config
from core.adapters.base import LiqCalldata, ProtocolAdapter
from core.gates import price_sanity as _sanity
from core.gates.safety_floor import SafetyGateProvider
from services.morpho_positions_fetcher import ORACLE_PRICE_SCALE

_WAD = 10 ** 18
_LLTV_SCALE = _WAD  # lltv is WAD-scaled (1e18)
# Morpho Blue liquidation constants (Morpho.sol / ConstantsLib.sol) — the on-chain source of
# the repaid↔seized relation. LIQUIDATION_CURSOR = 0.3e18, MAX_LIQUIDATION_INCENTIVE = 1.15e18.
_LIQUIDATION_CURSOR_WAD = 3 * 10 ** 17
_MAX_LIF_WAD = 115 * 10 ** 16


def inv_lif_wad(lltv_wad: int) -> int:
    """1/LIF in WAD — Morpho's liquidationIncentiveFactor, inverted (fixplan B1).

    On-chain (Morpho.sol::liquidate):
        LIF = min(1.15, WAD / (WAD − 0.3·(WAD − lltv)))   →   1/LIF = 0.7 + 0.3·lltv
    and the 1.15 cap on LIF is a FLOOR of 1/1.15 ≈ 0.8696 on the inverse (it only binds for
    lltv < 0.5). Morpho then charges
        repaidAssets ≈ seized × price / 1e36 / LIF
    i.e. it multiplies the quoted collateral by THIS number — not by lltv, which is what the
    builder used until 2026-08-14 (repaid overstated ~11% at lltv=0.86 → the flash never
    covered what Morpho pulled → revert on every fire). Same formula as
    services.morpho_positions_fetcher._bonus_from_lltv, which had it right all along.
    """
    inv = _WAD - (_LIQUIDATION_CURSOR_WAD * (_WAD - lltv_wad)) // _WAD
    return max(inv, (_WAD * _WAD) // _MAX_LIF_WAD)


class MorphoAdapter(ProtocolAdapter, SafetyGateProvider):
    name = "morpho"
    oracle_gate_kind = "morpho_market_oracle"

    # WETH is the dominant volatile collateral across Morpho's WETH/wstETH/WBTC markets; a
    # fresh engine Chainlink sample of it means the USD price pipeline compute_live_hf_morpho
    # relies on is warm (mirrors CompoundAdapter._WARM_ASSETS, cold-start incident 2026-06-17).
    _WARM_ASSETS = ("WETH",)
    _POSITION_MAX_AGE_SEC = float(getattr(config, "MORPHO_EMERGENCY_AGE_SEC", 300.0))
    # P1-2: возраст ПОСЛЕДНЕЙ ВЫБОРКИ цены (не последнего изменения), по источникам.
    _PRICE_MAX_AGE_SEC = float(getattr(config, "MORPHO_PRICE_MAX_AGE_SEC", 900.0))
    _DEX_SPOT_MAX_AGE_SEC = float(getattr(config, "MORPHO_DEX_SPOT_MAX_AGE_SEC", 180.0))

    def __init__(self, *, contract_address: str, operators: list | None = None):
        super().__init__(contract_address=contract_address, operators=operators)
        self._fetcher = None  # lazy isolated-cold-pool MorphoPositionsFetcher (S1/C4)

    @property
    def contract_address(self) -> str:
        """B5b: при включённом v5 (флаг + адрес) файры идут на MorphoLiquidatorV5 — те же
        операторы (deploy_v5.sh регистрирует KEY_1..4). Иначе — v4 из PROTOCOL_CONTRACTS."""
        if config.morpho_v5_active():
            return config.MORPHO_V5_CONTRACT_ADDRESS
        return self._contract_address

    # ── seam 2: position / HF model (S1/C4) ───────────────────────────────────
    # Read model ported from v2 (services/morpho_positions_fetcher.py): oracle 1e36,
    # market() exchange-rate (shares→assets), position() Multicall3, per-market marketId
    # registry, HF = coll_value_raw × lltv / borrow_raw. Interface mirrors
    # CompoundPositionsFetcher 1:1 (fetch_user_positions / fetch_multi_user_positions,
    # raises on the primary aggregate3 failure → caller rotates).
    def make_fetcher(self, w3, skip_throttle: bool = False):
        from services.morpho_positions_fetcher import MorphoPositionsFetcher
        return MorphoPositionsFetcher(w3, skip_throttle=skip_throttle)

    def _get_fetcher(self):
        if self._fetcher is None:
            # Variant A: isolated protocol cold pool (not the Aave cold pool), like Compound.
            from services.rpc_protocol_pool import get_protocol_w3
            self._fetcher = self.make_fetcher(get_protocol_w3())
        return self._fetcher

    def fetch_positions(self, addresses: list, batch_size: int = 10) -> dict:
        return self._get_fetcher().fetch_multi_user_positions(addresses, batch_size=batch_size)

    def compute_hf(self, pos, collateral_price: float) -> float:
        # Canonical hot-path HF (SKILL.md): price / liq_price — protocol-agnostic, same
        # as Aave/Compound. liq_price is computed by the fetcher (S1) as coll_price / hf.
        lp = getattr(pos, "liq_price", 0.0)
        return (collateral_price / lp) if lp > 0 else float("inf")

    def liq_trigger_price(self, pos) -> float:
        return getattr(pos, "liq_price", 0.0)

    # ── SafetyGateProvider seam (core.gates) — C7a (S3, 2026-07-20) ───────────
    # The universal SafetyGateFloor runs the cold-start / price-sanity guards against
    # Morpho's data. Morpho's HF trigger (compute_live_hf_morpho) is priced in the engine's
    # Chainlink USD basis (exact when the market oracle tracks Chainlink — the common
    # WETH/WBTC/wstETH case), so the "is the price pipeline warm" signal is the engine feed
    # for the position's symbols (plan §3.1). The PER-MARKET oracle.price() authority is
    # enforced separately by the gate's on-chain confirm (plan §3.4) + morpho_oracle_cache
    # freshness — NOT here (the floor is per-symbol, not per-market).
    def confirmed_price(self, sym: str):
        """USD price the gate prices the HF with: engine oracle reading (falls back to the
        plain engine price). Stablecoins resolve to $1 (no Chainlink feed streamed)."""
        if sym in config.STABLECOINS:
            return 1.0
        from cache.price_cache import get_oracle_price, get_price
        return get_oracle_price(sym) or get_price(sym)

    def price_is_fresh(self, sym: str, now: float) -> bool:
        """Positively-seeded + sane + ACTUALLY FRESH (≈ Aave Gate 12b). Stables are always
        seeded at $1; a volatile symbol needs a sane engine price (cold start → WETH≈$1 →
        insane → BLOCK) that was sampled recently.

        P1-2 (2026-08-21): the age half was missing — the method checked only "a price exists,
        is >0 and is plausible", so a feed frozen for hours passed as fresh (cbXRP sat on one
        value for 47 minutes straight during the 15.08 cascade while its market oracle moved).
        Freshness is measured on the SAMPLE timestamp, not on the last change: a Chainlink
        feed on a quiet market legitimately repeats its value, and blocking that would cost
        fires. What must block is a DEAD source — the poller stopped, or every RPC read fails.
        Hence two budgets: thin DEX-spot pools (30s poll, one endpoint) get a tight one,
        Chainlink-fed symbols get one wide enough for the 300s slow-poll cadence."""
        if sym in config.STABLECOINS:
            return True
        p = self.confirmed_price(sym)
        if not (p is not None and p > 0 and _sanity.is_sane(sym, p)):
            return False
        # P1 (2026-08-28): у cbADA/cbDOGE/cbXRP/SOL теперь ЕСТЬ Chainlink-фид, и они
        # одновременно в DEX_SPOT_PRICE_FEEDS (спот стал фолбэком). Бюджет свежести обязан
        # следовать за ОСНОВНЫМ источником: у Chainlink каденция HTTP-поллинга 300с при
        # живом WS, и тугой DEX-бюджет 180с зарубал бы такой символ как «мёртвый».
        _has_chainlink = sym in getattr(config, "CHAINLINK_FEEDS", {})
        max_age = (self._PRICE_MAX_AGE_SEC if _has_chainlink
                   else (self._DEX_SPOT_MAX_AGE_SEC
                         if sym in getattr(config, "DEX_SPOT_PRICE_FEEDS", {})
                         else self._PRICE_MAX_AGE_SEC))
        if max_age <= 0:
            return True
        from cache.price_cache import get_price_sample_age_sec
        age = get_price_sample_age_sec(sym)
        if age is None:
            # Никогда не выбиралась через update_price. Композитные/фолбэчные пути пишут
            # только oracle-кэш — тогда судим по нему, а не блокируем вслепую.
            from cache.price_cache import get_oracle_update_age_ms
            ms = get_oracle_update_age_ms(sym)
            age = (ms / 1000.0) if ms is not None else None
            if age is None:
                return False
        return age <= max_age

    def position_fresh(self, pos, now: float) -> bool:
        from cache.position_cache import safe_age
        age = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now, never=1e9)
        return age <= self._POSITION_MAX_AGE_SEC

    def engine_warm(self) -> bool:
        """Core volatile feed (WETH) freshly sampled and sane → USD price pipeline warm."""
        now = time.time()
        return all(self.price_is_fresh(s, now) for s in self._WARM_ASSETS)

    # ── collateral gate (plan §3.5) — swap-route existence ────────────────────
    def has_swap_route(self, coll_sym: str, loan_sym: str) -> bool:
        return morpho_has_swap_route(coll_sym, loan_sym)

    # ── seam 3: trigger gate (S3/C7) ──────────────────────────────────────────
    async def try_execute(self, borrower: str, pos, *args, **kwargs) -> bool:
        # Per-market oracle gate + shared primitives (try_claim, allocate_nonce,
        # _fire_async_coro, kill-switch). Wired at runtime in main.py under
        # `morpho ∈ SUPPORTED_PROTOCOLS` (live default since 2026-08-12) — real fire is
        # gated only by config.SNIPER_DRY_RUN from here on.
        from workers.morpho_gate import try_execute_morpho
        return await try_execute_morpho(self, borrower, pos, *args, **kwargs)

    # ── seam 4: calldata (S3/C6) ──────────────────────────────────────────────
    def build_calldata(
        self,
        result: dict,
        borrower: str,
        collateral_asset: str,
        debt_asset: str,
        debt_to_cover_wei: int,
        swap_path: bytes,
        min_profit_wei: int,
        collateral_symbol: str,
        deadline: int | None = None,
    ) -> LiqCalldata:
        """Seam-4 wrapper: Morpho computes its own seized/flash sizing + swap path from the
        fetcher `result` record (the Aave-shaped positional args are ignored, like Compound)."""
        return LiqCalldata(self.contract_address, self.build_liquidation(result, borrower), None)

    # ── sizing plan: single source of truth for calldata AND the economic gate ──
    def plan_liquidation(self, record: dict, fresh: dict | None = None,
                         pool_overlay: dict | None = None) -> dict:
        """Size one liquidation: seized → repaid → flash, honouring the pool-depth cap (B3а)
        and the §3.7 over-repay clamp. Pure arithmetic, no RPC — so workers.morpho_gate can
        price EXACTLY what it is about to fire instead of a parallel estimate.

        `fresh` optionally overrides the record snapshot with the on-chain confirm's state
        ({oracle_price, collateral_raw, borrow_raw}, B2) — the calldata is then built on
        chain-authoritative numbers instead of a up-to-30s-old scan record.

        `pool_overlay` (BR9d, v5 only): pool states AFTER the round's earlier shots
        (morpho_v5_router.consume_legs) — joint sale of one N*.

        Raises ValueError on anything unsizeable so the caller skips (fail-CLOSED)."""
        mp = record.get("market_params") or {}
        loan_token = mp.get("loanToken")
        coll_token = mp.get("collateralToken")
        oracle = mp.get("oracle")
        irm = mp.get("irm")
        lltv_wad = int(mp.get("lltv_wad", record.get("lltv_wad", 0)) or 0)
        coll_sym = record.get("collateral_symbol", "")
        loan_sym = record.get("debt_symbol", "")
        loan_dec = int(record.get("loan_decimals", 18))

        fresh = fresh or {}
        oracle_price = int(fresh.get("oracle_price") or record.get("oracle_price", 0) or 0)
        collateral_raw = int(fresh.get("collateral_raw") or record.get("collateral_raw", 0) or 0)
        borrow_raw = int(fresh.get("borrow_raw") or record.get("borrow_raw", 0) or 0)

        if not (loan_token and coll_token and oracle and irm) or lltv_wad <= 0:
            raise ValueError(f"morpho build: incomplete market_params for {coll_sym}/{loan_sym}")
        if collateral_raw <= 0 or oracle_price <= 0:
            raise ValueError("morpho build: non-positive collateral/oracle_price")
        # №8: флеш берётся ПО АДРЕСУ loanToken из market_params — его и проверяем, а не
        # только символ (символ приходит из нашей же карты адресов, но собирать calldata на
        # токене, которого нет в резервах Aave, значит гарантированный revert на
        # flashLoanSimple). Fail-CLOSED: гейт скипнет позицию.
        _v5 = config.morpho_v5_active()     # B5b: без flash-займа гейт резерва Aave не нужен
        if not _v5 and not config.is_flash_loanable(loan_token):
            raise ValueError(f"morpho build: {loan_sym or loan_token} is not an Aave Base "
                             f"reserve — flashLoanSimple would revert")
        if not self.has_swap_route(coll_sym, loan_sym):
            raise ValueError(f"morpho build: no swap route for {coll_sym}→{loan_sym} (exotic)")

        inv_lif = inv_lif_wad(lltv_wad)

        def _repaid_for(seized_raw: int) -> int:
            # Morpho rounds the repay UP (wDivUp/toSharesUp) — round up here too so the flash
            # is never a wei short of what liquidate() pulls.
            num = seized_raw * oracle_price * inv_lif
            den = ORACLE_PRICE_SCALE * _WAD
            return -(-num // den)

        def _seized_for(repaid_raw: int) -> int:
            return (repaid_raw * ORACLE_PRICE_SCALE * _WAD) // (oracle_price * inv_lif)

        def _quoted_for(seized_raw: int) -> int:
            # Morpho's seizedAssetsQuoted: the collateral valued in LOAN-token raw units.
            return (seized_raw * oracle_price) // ORACLE_PRICE_SCALE

        # USD basis: the MARKET ORACLE quote × the loan token's USD price — one consistent
        # basis for both legs (this is what the swap actually delivers), not the record's
        # separately-sourced collateral_usd, which can be a snapshot older than `fresh`.
        from cache.price_cache import get_price
        loan_price = 1.0 if loan_sym in config.STABLECOINS else (get_price(loan_sym) or 0.0)
        loan_unit = 10 ** loan_dec

        def _usd(loan_raw: int) -> float:
            return (loan_raw / loan_unit) * loan_price if loan_price > 0 else 0.0

        base_plan = {
            "loan_token": loan_token, "coll_token": coll_token, "oracle": oracle, "irm": irm,
            "lltv_wad": lltv_wad, "coll_sym": coll_sym, "loan_sym": loan_sym,
            "loan_decimals": loan_dec, "oracle_price": oracle_price,
            "inv_lif_wad": inv_lif, "lif": _WAD / inv_lif, "loan_price": loan_price,
        }
        if _v5:
            return self._plan_v5(base_plan, collateral_raw, borrow_raw, loan_unit,
                                 _repaid_for, _seized_for, _quoted_for, _usd, pool_overlay)

        # ── venue + size, chosen together on money (B3а + B3в) ────────────────
        # Uniswap V3 and Aerodrome SlipStream are both one atomic swap inside the same flash
        # loan, so the route is simply whichever CLEARS THE MOST after costs. Depth alone
        # would pick wrong (cbBTC→USDC via the $14.4M cbBTC/WETH pool looks deeper than the
        # $8.97M direct one, but costs 0.30% instead of 0.011%); fees alone would pick wrong
        # on a pool too thin to hold the position. Score each candidate at the size it can
        # actually absorb — Morpho allows PARTIAL liquidation, so a route's cap is a size,
        # not a veto:
        #     profit ≈ notional × [(1 − fee) × (1 − slippage) − 1/LIF]
        from analysis.dex_liquidity_model import estimate_price_impact, optimal_trade_size_usd
        impact_pct = float(getattr(config, "MORPHO_MAX_POOL_IMPACT_PCT", 0.005))
        opt_frac = float(getattr(config, "MORPHO_SIZE_OPTIMUM_FRACTION", 0.75))
        position_quoted = _quoted_for(collateral_raw)
        inv_lif_frac = inv_lif / _WAD

        best = None
        for cand in config.swap_route_candidates(coll_sym, loan_sym):
            cap_quoted = position_quoted
            if loan_price > 0 and cand["liquidity_usd"] > 0:
                # №7: размер = ОПТИМУМ ПРИБЫЛИ (с запасом на занижение impact'а моделью),
                # а не «сколько разрешает константа». Константа осталась ЖЁСТКИМ потолком:
                # аналитика стоит на constant-product приближении, которое на
                # concentrated-liquidity пуле оптимистично, и потолок — это защита от
                # ошибки самой модели, а не оценка прибыли.
                cap_usd = min(opt_frac * optimal_trade_size_usd(cand["liquidity_usd"],
                                                               cand["fee_rate"], inv_lif_frac),
                              impact_pct * cand["liquidity_usd"])
                if cap_usd <= 0:
                    continue     # маршрут убыточен при любом размере (fee ≥ бонуса)
                cap_quoted = min(cap_quoted, int(cap_usd / loan_price * loan_unit))
            if cap_quoted <= 0:
                continue
            notional_usd = _usd(cap_quoted) or (cap_quoted / loan_unit)
            slip = estimate_price_impact(notional_usd, cand["liquidity_usd"])
            margin = (1.0 - cand["fee_rate"]) * (1.0 - slip) - inv_lif_frac
            score = notional_usd * margin
            # Tie-break on ROBUSTNESS, not on the last dollar of the model. Two routes within
            # 2% of each other are a coin flip given that the depth table is a snapshot and
            # SlipStream fees are set by Aerodrome's fee manager and can move; the cheaper,
            # shorter route is the one that survives both drifting. (Real case: cbBTC→USDC
            # scores 1442 through the 0.30%-fee cbBTC/WETH pool vs 1435 direct at 0.011% —
            # $7 of modelled edge for 27× the fee sensitivity and an extra hop.)
            if best is None:
                best = (score, cand, cap_quoted)
                continue
            b_score, b_cand, _ = best
            if score > b_score * 1.02:
                best = (score, cand, cap_quoted)
            elif score > b_score * 0.98:
                b_hops = 2 if b_cand["needs_tail"] else 1
                hops = 2 if cand["needs_tail"] else 1
                if (cand["fee_rate"], hops) < (b_cand["fee_rate"], b_hops):
                    best = (score, cand, cap_quoted)
        if best is None:
            raise ValueError(f"morpho build: no priced swap route for {coll_sym}→{loan_sym}")
        _, route, cap_quoted = best
        route_liq_usd = route["liquidity_usd"]

        seized = collateral_raw
        depth_capped = False
        if cap_quoted < position_quoted:
            cap_raw = cap_quoted * ORACLE_PRICE_SCALE // oracle_price
            if 0 < cap_raw < seized:
                seized, depth_capped = cap_raw, True

        # ── §3.7 guard: never pull repaidAssets > the outstanding borrow ──────
        # If the position partially healed since the snapshot (HF↑ toward 1), an unclamped
        # seize underflows position.borrowShares inside Morpho → revert. Clamp a hair under
        # (×0.999). The on-chain confirm still gates HF<1 at fire.
        repaid = _repaid_for(seized)
        if borrow_raw > 0 and repaid > borrow_raw:
            seized = min(seized, _seized_for(borrow_raw * 999 // 1000))
            repaid = _repaid_for(seized)
        if seized <= 0 or repaid <= 0:
            raise ValueError("morpho build: non-positive seized/repaid after guard")

        buffer_bps = int(getattr(config, "MORPHO_FLASH_BUFFER_BPS", 30))
        flash_amount = repaid * (10_000 + buffer_bps) // 10_000

        return {
            "loan_token": loan_token, "coll_token": coll_token, "oracle": oracle, "irm": irm,
            "lltv_wad": lltv_wad, "coll_sym": coll_sym, "loan_sym": loan_sym,
            "loan_decimals": loan_dec, "oracle_price": oracle_price,
            "inv_lif_wad": inv_lif, "lif": _WAD / inv_lif,
            "seized": seized, "repaid": repaid, "flash_amount": flash_amount,
            "seized_usd": _usd(_quoted_for(seized)), "repaid_usd": _usd(repaid),
            "loan_price": loan_price, "depth_capped": depth_capped,
            "route_liquidity_usd": route_liq_usd,
            "venue": route["venue"], "route": route,
        }

    @staticmethod
    def _race_leg_gwei(split: dict, repaid_per_coll: float, base: dict, loan_unit: int) -> float:
        """BR14b: чаевые (gwei), которые политика ставки даст плану `split` в гонке (H2-3, race) —
        GAS_TIP_PROFIT_PCT от оценки на газ плана, потолок GAS_TIP_MAX_WEI и MORPHO_V5_LEG_GAS_TIP_MAX_GWEI.
        Оценка — выход ног минус возврат Morpho, без газа (как estimate_net_profit_usd до чаевых)."""
        from cache.gas_cache import get_fire_tip_wei
        from core.adapters.v5_pools import V5_GAS_EXTRA_BY_COLLATERAL
        edge_raw = float(split["out"]) - float(split["seized"]) * repaid_per_coll
        if edge_raw <= 0 or base["loan_price"] <= 0:
            return 0.0
        est_usd = edge_raw / loan_unit * base["loan_price"]
        gas = int(split["gas"]) + V5_GAS_EXTRA_BY_COLLATERAL.get(base["coll_sym"], 0)
        mult = float(getattr(config, "MORPHO_V5_GAS_LIMIT_MULT", 1.3))
        tip = get_fire_tip_wei(est_usd, max(gas, int(gas * mult)),
                               float(getattr(config, "GAS_MULTIPLIER_ATTACK", 1.0)),
                               race=True, expected_gas=gas) / 1e9
        cap = float(getattr(config, "MORPHO_V5_LEG_GAS_TIP_MAX_GWEI", 0.0) or 0.0)
        return min(tip, cap) if cap > 0 else tip

    def _plan_v5(self, base: dict, collateral_raw: int, borrow_raw: int, loan_unit: int,
                 _repaid_for, _seized_for, _quoted_for, _usd,
                 pool_overlay: dict | None = None) -> dict:
        """B5b: размер и ноги под MorphoLiquidatorV5 — core/adapters/morpho_v5_router.

        Размер выбирает налив (кусок уходит, пока приносит больше, чем за него вернуть
        Morpho), поэтому отдельного depth-cap'а и opt_frac здесь нет. Flash-премии нет.
        Состояние пулов — только свежее (services/v5_pool_state), иначе ValueError → skip."""
        from core.adapters import morpho_v5_router as _router
        from core.adapters.v5_pools import V5_GAS_EXTRA_BY_COLLATERAL
        from services import v5_pool_state as _pool_state
        from cache.gas_cache import get_gas_price
        from cache.price_cache import get_price

        repaid_per_coll = base["oracle_price"] * base["inv_lif_wad"] / (ORACLE_PRICE_SCALE * _WAD)
        try:
            eth_usd = float(get_price("WETH") or 0.0)
        except Exception:
            eth_usd = 0.0

        def _per_unit(gwei: float) -> float:
            """Цена единицы газа в loan-raw при цене газа `gwei`."""
            if eth_usd <= 0 or base["loan_price"] <= 0:
                return 0.0
            return gwei * 1e9 * eth_usd / 1e18 / base["loan_price"] * loan_unit

        try:
            base_gwei = float(get_gas_price())
        except Exception:
            base_gwei = 0.0
        now = time.time()
        mode = _pool_state.tick_mode()           # BR9c: off | shadow | on
        get_state = _router.overlaid(_pool_state.get_state, pool_overlay)   # BR9d
        get_ticks = _pool_state.get_ticks if mode == "on" else None
        split = _router.plan_split(base["coll_sym"], base["loan_sym"], collateral_raw,
                                   repaid_per_coll, _per_unit(base_gwei),
                                   get_state, now, get_ticks)
        leg_mode = str(getattr(config, "MORPHO_V5_LEG_GAS_RACE", "off") or "off")
        leg_info = None
        if leg_mode in ("shadow", "on") and split["seized"] > 0:
            # BR14b: второй план — ноги по цене ставки гонки, которую политика даст этому призу.
            race_gwei = self._race_leg_gwei(split, repaid_per_coll, base, loan_unit)
            if race_gwei > base_gwei:
                alt = _router.plan_split(base["coll_sym"], base["loan_sym"], collateral_raw,
                                         repaid_per_coll, _per_unit(base_gwei + race_gwei),
                                         get_state, now, get_ticks)
                use = leg_mode == "on" and alt["seized"] > 0
                _router.note_leg_gas(int(split["gas"]), int(alt["gas"]), float(split["out"]),
                                     float(alt["out"]), race_gwei, use)
                leg_info = {"mode": leg_mode, "race_gwei": round(race_gwei, 4), "applied": use,
                            "gas_base": int(split["gas"]), "gas_race": int(alt["gas"]),
                            "legs_base": len(split["legs"]), "legs_race": len(alt["legs"])}
                if use:
                    split = alt
        if split["seized"] <= 0:
            raise ValueError(f"morpho v5: no sellable size for {base['coll_sym']}→"
                             f"{base['loan_sym']} (fresh paths={split['paths']})")
        seized = min(int(split["seized"]), collateral_raw)
        # §3.7: не тянуть repaid больше долга — режем размер, ноги и выход пропорционально
        # (меньший размер = меньше слиппеджа, так что пропорция — консервативная оценка).
        repaid = _repaid_for(seized)
        if borrow_raw > 0 and repaid > borrow_raw:
            seized = min(seized, _seized_for(borrow_raw * 999 // 1000))
            repaid = _repaid_for(seized)
        if seized <= 0 or repaid <= 0:
            raise ValueError("morpho v5: non-positive seized/repaid after guard")
        k = seized / float(split["seized"])
        legs = [{**leg, "amount": int(leg["amount"] * k), "out": leg["out"] * k}
                for leg in split["legs"]]
        expected_out = split["out"] * k
        if mode in ("shadow", "on"):
            # BR9c тень: те же ноги второй моделью (как исполнит контракт — нога за ногой).
            try:
                other = _router.reprice_legs(legs, get_state, now,
                                             None if mode == "on" else _pool_state.get_ticks)
                if other is not None:
                    cp_out, tick_out = (other, expected_out) if mode == "on" else (expected_out, other)
                    _pool_state.note_tick_compare(cp_out, tick_out, float(repaid))
            except Exception:
                pass
        return {
            **base,
            "seized": seized, "repaid": repaid, "flash_amount": 0,
            "seized_usd": _usd(_quoted_for(seized)), "repaid_usd": _usd(repaid),
            "depth_capped": seized < collateral_raw,
            "v5": True, "legs": legs, "leg_gas": leg_info,
            "gas_estimate": int(split["gas"]) + V5_GAS_EXTRA_BY_COLLATERAL.get(base["coll_sym"], 0),
            "ticks_crossed": int(split.get("ticks_crossed", 0) or 0),        # MP4
            "expected_out_raw": expected_out, "expected_out_usd": _usd(int(expected_out)),
            "venue": "v5", "route_liquidity_usd": 0.0,
            "route": {"venue": "v5", "fee_rate": 0.0, "liquidity_usd": 0.0,
                      "needs_tail": False, "legs": len(legs)},
        }

    def estimate_net_profit_usd(self, record: dict, plan: dict | None = None) -> float:
        """Net USD the fire would actually clear, on the sizing that will actually be sent.

        Prices the CONTRACT's binding constraint, not a gross bonus: the swap's
        amountOutMinimum is `repaidAssets + premium + minProfit` (FlashLiquidatorProtocol v4),
        so the swap fee, the slippage and the gas all come out of the incentive before
        anything is profit (fixplan B2/B3б/D3):

            net ≈ seized_usd × (1 − swap_fee) × (1 − slippage) − repaid_usd − premium − gas

        The flash BUFFER is not subtracted: v4 stopped charging the swap for the unspent part
        of the flash, which never leaves the contract (that was the B2 tax).

        Returns 0.0 when the position cannot be sized/priced (→ soft gate blocks the fire)."""
        try:
            plan = plan or self.plan_liquidation(record)
        except Exception:
            return 0.0
        seized_usd = float(plan.get("seized_usd", 0.0) or 0.0)
        repaid_usd = float(plan.get("repaid_usd", 0.0) or 0.0)
        if seized_usd <= 0 or repaid_usd <= 0:
            return 0.0

        if plan.get("v5"):
            # B5b: выход ног уже посчитан роутером по живому состоянию пулов (комиссии и
            # слиппедж внутри); flash-премии нет; газ — по плану (ноги × хопы), а не потолок.
            from cache.gas_cache import get_gas_price
            try:
                from cache.price_cache import get_price
                eth_usd = float(get_price("WETH") or 0.0)
            except Exception:
                eth_usd = 0.0
            gas_units = int(plan.get("gas_estimate", 0) or 0)
            gas_usd = (get_gas_price() * 1e9) * gas_units * eth_usd / 1e18 if eth_usd > 0 else 0.0
            if config.PROFIT_GATE_EXCL_GAS:      # 22.10: газ — плата за боевую проверку, гейт по свопу
                gas_usd = 0.0
            return float(plan.get("expected_out_usd", 0.0) or 0.0) - repaid_usd - gas_usd

        # Fee of the route actually chosen (Aerodrome leg + any Uniswap tail).
        fee_rate = float((plan.get("route") or {}).get("fee_rate", 0.003))
        # Constant-product impact on the THINNEST leg of the route (dex_liquidity_model's
        # model, fed by the verified static depth table rather than the Aave-only live cache).
        from analysis.dex_liquidity_model import estimate_price_impact
        slippage = estimate_price_impact(seized_usd, float(plan.get("route_liquidity_usd", 0.0)))

        flash_usd = repaid_usd * float(plan["flash_amount"]) / float(plan["repaid"])
        premium_usd = flash_usd * float(getattr(config, "FLASH_LOAN_FEE_RATE", 0.0009))
        swap_out_usd = seized_usd * (1.0 - fee_rate) * (1.0 - slippage)

        from cache.gas_cache import get_gas_price
        eth_usd = 0.0
        try:
            from cache.price_cache import get_price
            eth_usd = float(get_price("WETH") or 0.0)
        except Exception:
            pass
        gas_units = int(getattr(config, "MORPHO_GAS_LIMIT", 800_000))
        gas_usd = (get_gas_price() * 1e9) * gas_units * eth_usd / 1e18 if eth_usd > 0 else 0.0
        if config.PROFIT_GATE_EXCL_GAS:
            gas_usd = 0.0

        return swap_out_usd - repaid_usd - premium_usd - gas_usd

    # ── Morpho-native calldata builder (ported from v2 build_liquidation_tx) ──
    def build_liquidation(self, record: dict, borrower: str, fresh: dict | None = None,
                          plan: dict | None = None) -> bytes:
        """Build the liquidation calldata from a fetcher record (+ the confirm's fresh chain
        state when available): liquidateMorpho (OP=8) for a Uniswap V3 route, or
        liquidateMorphoAerodrome (OP=11) when plan_liquidation picked Aerodrome. No RPC here
        — plan_liquidation does the sizing and the gate's on-chain confirm (plan §3.4) is the
        authority on freshness. Raises on any failure (missing market/route/non-positive
        sizing) so the gate skips (fail-CLOSED)."""
        from analysis.profit_router import select_best_route

        plan = plan or self.plan_liquidation(record, fresh)   # reuse the gate's plan if priced
        coll_sym, loan_sym = plan["coll_sym"], plan["loan_sym"]
        seized_usd = float(plan.get("seized_usd", 0.0) or 0.0)

        # ── on-chain min-profit backstop (loan-token raw units) ───────────────
        min_profit_usd = float(getattr(config, "MORPHO_MIN_PROFIT_USD", 3.0))
        loan_price = float(plan["loan_price"])
        min_profit_wei = (int((min_profit_usd / loan_price) * (10 ** plan["loan_decimals"]))
                          if loan_price > 0 else 0)
        # B4: own deadline constant — the shared TX_DEADLINE_SEC (30s) equals the calldata
        # reuse TTL, leaving zero margin for inclusion ("FLP: EXPIRED" on a late fire).
        deadline = int(time.time()) + int(getattr(config, "MORPHO_TX_DEADLINE_SEC", 120))

        if plan.get("v5"):
            return self._encode_v5(plan, borrower, min_profit_wei, deadline)

        common = dict(
            loan_token=plan["loan_token"], collateral_token=plan["coll_token"],
            oracle=plan["oracle"], irm=plan["irm"], lltv_wad=plan["lltv_wad"],
            borrower=borrower, seized_assets_wei=plan["seized"],
            debt_asset=plan["loan_token"], flash_amount_wei=plan["flash_amount"],
            min_profit_wei=min_profit_wei, deadline=deadline,
        )

        route = plan["route"]
        if route["venue"] == "aerodrome":
            # Leg 1 is the Aerodrome pool (keyed by tickSpacing); leg 2, when the leg does not
            # already land in the loan token, is an ordinary Uniswap path from the mid token.
            out_sym = route["out_symbol"]
            out_addr = config.token_address(out_sym)
            if not out_addr:
                raise ValueError(f"morpho build: no address for Aerodrome mid token {out_sym}")
            tail = b""
            if route["needs_tail"]:
                tail = select_best_route(
                    collateral_asset=Web3.to_checksum_address(out_addr),
                    collateral_symbol=out_sym,
                    debt_asset=Web3.to_checksum_address(plan["loan_token"]),
                    debt_symbol=loan_sym,
                    collateral_received_usd=seized_usd,
                )["swap_path"]
            from analysis.calldata_encoder import encode_liquidate_morpho_aerodrome
            return encode_liquidate_morpho_aerodrome(
                aero_token_out=out_addr, tick_spacing=route["tick_spacing"],
                tail_swap_path=tail, **common,
            )

        # ── Uniswap V3 route: collateralToken → loanToken, sized on the CAPPED notional ──
        swap_path = select_best_route(
            collateral_asset=Web3.to_checksum_address(plan["coll_token"]),
            collateral_symbol=coll_sym,
            debt_asset=Web3.to_checksum_address(plan["loan_token"]),
            debt_symbol=loan_sym,
            collateral_received_usd=seized_usd,
        )["swap_path"]
        from analysis.calldata_encoder import encode_liquidate_morpho
        return encode_liquidate_morpho(swap_path=swap_path, **common)

    @staticmethod
    def _encode_v5(plan: dict, borrower: str, min_profit_wei: int, deadline: int) -> bytes:
        """B5b: calldata MorphoLiquidatorV5.liquidate — ноги из плана, хопы `pool.swap`.
        Последняя нога — amountIn=0 («весь непроданный остаток»): округления кусков налива
        не оставляют залог на контракте."""
        from analysis.calldata_encoder import V5_HOP_V3_POOL, encode_liquidate_morpho_v5
        legs = []
        n = len(plan["legs"])
        for i, leg in enumerate(plan["legs"]):
            hops = []
            for pool, _tin, tout, _venue in leg["hops"]:
                addr = config.token_address(tout)
                if not addr:
                    raise ValueError(f"morpho v5: no address for hop token {tout}")
                hops.append((V5_HOP_V3_POOL, pool, addr, b""))
            legs.append((0 if i == n - 1 else int(leg["amount"]), hops))
        return encode_liquidate_morpho_v5(
            loan_token=plan["loan_token"], collateral_token=plan["coll_token"],
            oracle=plan["oracle"], irm=plan["irm"], lltv_wad=plan["lltv_wad"],
            borrower=borrower, legs=legs, seized_assets_wei=int(plan["seized"]),
            min_profit_wei=min_profit_wei, deadline=deadline,
        )


def morpho_has_swap_route(coll_sym: str, loan_sym: str) -> bool:
    """Гейт маршрута Morpho (MorphoAdapter.has_swap_route и учёт промахов morpho_discovery —
    одна проверка, 15.10: промахи писали no_swap_route по статическому конфигу, гейт — по таблице v5).

    True iff this collateral can be atomically swapped to the loan token. Morpho's big
    tickets are often on exotic collateral (PT/GLV/thBILL/sUSDai/RLP) with no Uniswap V3
    path → the flash-swap leg would revert; those markets must be skipped (plan §3.5).

    When MORPHO_COLLATERAL_WHITELIST is non-empty it is an explicit allowlist of symbols.
    Empty → fall back to the engine's KNOWN-SWAPPABLE set: a symbol is swappable iff it is
    a whitelisted collateral (those all have validated Uniswap routes — that is precisely
    why they are whitelisted for the Aave engine).

    FIX (2026-08-05, Phase 5 continuation): whitelist membership alone used to be treated
    as "has a route", but config.get_swap_path_info() falls back to a PHANTOM 3000-fee
    direct pool for ANY (coll_sym, loan_sym) pair missing from UNISWAP_FEE_TIERS/
    MULTI_HOP_PATHS — it does not raise or return None, it returns a fully-formed route
    dict. A whitelisted symbol with no real fee-tier entry (e.g. same-asset stable pairs,
    or a Base collateral whose fee tier just hasn't been catalogued yet) would silently
    pass this gate and then get routed through a pool that may not exist or have the
    wrong fee, misprofit-pricing the liquidation instead of skipping it. This method now
    additionally requires a REAL entry in UNISWAP_FEE_TIERS/MULTI_HOP_PATHS (or a same-
    asset X→X pair, which needs no swap at all) — whitelist membership is necessary but
    no longer sufficient.

    B3в (2026-08-14): an Aerodrome SlipStream route counts too, now that the contract can
    execute one (OP=11). That is not a formality — LBTC has NO Uniswap V3 liquidity on
    Base at all and was skipped here on every tick; its $3.39M LBTC/cbBTC Aerodrome pool
    makes it liquidatable for the first time.

    Readiness №8 (2026-08-14): the LOAN side is now gated on "is an Aave v3 Base reserve",
    not on "is a token the engine knows". The flash leg is POOL.flashLoanSimple(this,
    loanToken, …), so a loan token Aave does not list reverts the whole tx with the gas
    burnt. The old condition passed the whole of STABLECOINS, which deliberately contains
    USDT/DAI — real Base tokens that Aave Base does NOT list. Harmless today (the entire
    Base Morpho volume is borrowed in USDC, verified via blue-api 2026-08-14), but Morpho
    is permissionless: a loan=USDT market can appear any day.

    B5b (2026-09-28): на v5 flash-займа нет → гейт резерва Aave не нужен; маршрут есть,
    если в таблице пулов v5 есть путь ≤2 хопов (свежесть состояния проверит сайзинг)."""
    if config.morpho_v5_active():
        wl = getattr(config, "MORPHO_COLLATERAL_WHITELIST", []) or []
        if wl and coll_sym not in wl:
            return False
        from core.adapters.morpho_v5_router import has_route
        return has_route(coll_sym, loan_sym)
    if not config.is_flash_loanable(loan_sym):
        return False
    wl = getattr(config, "MORPHO_COLLATERAL_WHITELIST", []) or []
    if wl:
        if coll_sym not in wl:
            return False
    else:
        known_coll = {info["symbol"] for info in config.COLLATERAL_WHITELIST.values()}
        if coll_sym not in known_coll:
            return False
        # (Отдельной проверки «loan известен движку» здесь больше нет: гейт резервов
        # Aave выше строго уже — каждый резерв Base есть в COLLATERAL_WHITELIST.)
    return config.has_any_swap_route(coll_sym, loan_sym)
