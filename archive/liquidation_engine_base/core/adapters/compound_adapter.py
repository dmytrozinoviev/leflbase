"""
CompoundAdapter — protocol adapter #2 (Phase B, 2026-06-17).

Compound v3 (Comet) on Base. Unlike the Aave adapter (a strangler-fig wrapper
over existing code), Compound is implemented from scratch against the four ProtocolAdapter
seams, REUSING the protocol-agnostic hot path (sniper broadcast, wallet/nonce, kill-switch,
RPC pools). The read-side (Comet HF/liq_price model) lives in
services/compound_positions_fetcher.py; this adapter wires it to the engine + encodes
the liquidateCompound / liquidateCompoundMulti calldata for FlashLiquidatorProtocol.

Discovery/refresh is an ISOLATED feeder (workers/compound_scan_worker.py) that writes
Position(protocol="compound") into the shared watchlist_cache — the live Aave
borrowers_queue/breakdown is NOT touched (Aave-safe, per STRATEGY_DECISION).

Target contract: config.PROTOCOL_CONTRACTS["compound"] → FlashLiquidatorProtocol
0x605E4269… (Compound OP=6/13), where the dedicated Compound operator wallets are
addOperator()'d. The trigger gate (seam 3, try_execute) lands in step B5.
"""

from __future__ import annotations

import time

import config
from core.adapters.base import LiqCalldata, ProtocolAdapter
from core.gates import price_sanity as _sanity
from core.gates.safety_floor import SafetyGateProvider
from services.compound_positions_fetcher import (
    COLLATERAL_ADDRESSES,
    COMPOUND_MARKETS,
    _DEFAULT_STORE_FRONT_PRICE_FACTOR,
    _LIQUIDATE_COLLATERAL_FACTORS,
)


class CompoundAdapter(ProtocolAdapter, SafetyGateProvider):
    name = "compound"
    oracle_gate_kind = "compound_comet_feed"

    def __init__(self, *, contract_address: str, operators: list | None = None):
        super().__init__(contract_address=contract_address, operators=operators)
        self._fetcher = None  # lazy cold-pool CompoundPositionsFetcher

    # ── seam 2: position / HF model ───────────────────────────────────────────
    def make_fetcher(self, w3, skip_throttle: bool = False):
        from services.compound_positions_fetcher import CompoundPositionsFetcher
        return CompoundPositionsFetcher(w3, skip_throttle=skip_throttle)

    def _get_fetcher(self):
        if self._fetcher is None:
            # Variant A: isolated protocol cold pool (not the Aave cold pool).
            from services.rpc_protocol_pool import get_protocol_w3
            self._fetcher = self.make_fetcher(get_protocol_w3())
        return self._fetcher

    def fetch_positions(self, addresses: list, batch_size: int = 10) -> dict:
        return self._get_fetcher().fetch_multi_user_positions(addresses, batch_size=batch_size)

    def compute_hf(self, pos, collateral_price: float) -> float:
        lp = getattr(pos, "liq_price", 0.0)
        return (collateral_price / lp) if lp > 0 else float("inf")

    # ── SafetyGateFloor seam (core.gates) ─────────────────────────────────────
    # Universal safety gates run against Compound's data. The cold-start protection is
    # `price_is_fresh`: it requires a FRESH Comet-feed sample (comet_price_cache) — empty on
    # a cold restart → blocks → the false-HF burst (incident 2026-06-17) cannot fire.
    # WETH is the dominant volatile collateral across Comet markets; a fresh Comet sample of
    # it means the price pipeline is alive. (USDC base is a stable ≈$1 and is gated per-asset
    # via price_is_fresh, so it need not be part of the coarse warm-up signal.)
    _WARM_ASSETS = ("WETH",)
    _POSITION_MAX_AGE_SEC = float(getattr(config, "COMPOUND_LIQ_PRICE_MAX_AGE_SEC", 120.0))

    def confirmed_price(self, sym: str):
        """The USD price the gate actually prices the HF with: real-time oracle reading
        rebased into Comet's feed basis (None when neither is available)."""
        from cache import comet_price_cache as _cpx
        from cache.price_cache import get_oracle_price, get_price
        live = get_oracle_price(sym)
        if live is None:
            live = get_price(sym)
        return _cpx.comet_basis_price(sym, live)

    def price_is_fresh(self, sym: str, now: float) -> bool:
        """Positively-seeded + fresh (≈ Aave Gate 12b). Requires a fresh Comet-feed sample
        (the compound price pipeline is alive & warm) AND a sane resulting price. Cold
        restart → comet_price_cache empty → not fresh → BLOCK."""
        from cache import comet_price_cache as _cpx
        if _cpx.get_comet_price(sym, now) is None:
            return False
        return _sanity.is_sane(sym, self.confirmed_price(sym))

    def position_fresh(self, pos, now: float) -> bool:
        from cache.position_cache import safe_age
        age = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now, never=1e9)
        return age <= self._POSITION_MAX_AGE_SEC

    def engine_warm(self) -> bool:
        """Core Comet feeds (WETH + USDC base) freshly sampled → price pipeline is warm."""
        from cache import comet_price_cache as _cpx
        now = time.time()
        return all(_cpx.get_comet_price(s, now) is not None for s in self._WARM_ASSETS)

    def liq_trigger_price(self, pos) -> float:
        return getattr(pos, "liq_price", 0.0)

    # ── seam 3: trigger gate (B5) ──────────────────────────────────────────────
    async def try_execute(self, borrower: str, pos, *args, **kwargs) -> bool:
        # Wired in step B5 (Comet isLiquidatable / Comet price-feed gate + shared
        # primitives: try_claim, allocate_nonce, _fire_async_coro). Until then the
        # feeder may populate the watchlist but Compound does not fire.
        from workers.compound_gate import try_execute_compound
        return await try_execute_compound(self, borrower, pos, *args, **kwargs)

    # ── seam 4: calldata ──────────────────────────────────────────────────────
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
        """Encode the Compound liquidation. `result` is the fetcher record (carries
        market/comet/colls_breakdown); the Aave-shaped positional args are ignored —
        Compound computes its own flash sizing + swap path internally. Returns the
        multi-collateral bundle when ≥2 significant collaterals, else single-asset."""
        cd = self.build_liquidation(result, borrower)
        return LiqCalldata(self.contract_address, cd, None)

    # ── Compound-native calldata builder (ported from v2 build_liquidation_tx) ────
    def build_liquidation(self, record: dict, borrower: str) -> bytes:
        """Build liquidateCompound / liquidateCompoundMulti calldata from a fetcher
        record. Prefers the multi-collateral bundle (absorb pulls ALL collateral; the
        single entry-point would leave N-1 assets on the table). Raises on failure."""
        from cache.price_cache import get_price

        market_name = record["market_name"]
        market = COMPOUND_MARKETS[market_name]
        base_asset = market["base_asset"]
        base_decimals = market["base_decimals"]
        comet_addr = market["comet_address"]
        base_token_addr = COLLATERAL_ADDRESSES.get(base_asset, "")
        base_price = get_price(base_asset) or 1.0
        store_front = float(record.get("store_front_price_factor", _DEFAULT_STORE_FRONT_PRICE_FACTOR))
        colls_breakdown = record.get("colls_breakdown", {}) or {}

        # Significant collaterals (≥ threshold), largest-first — for the multi bundle.
        if getattr(config, "COMPOUND_MULTI_LIQ_ENABLED", True):
            min_usd = float(getattr(config, "COMPOUND_MULTI_MIN_PER_ASSET_USD", 500.0))
            significants = sorted(
                ({"symbol": s, "address": COLLATERAL_ADDRESSES.get(s, ""),
                  "value_usd": info["value_usd"], "decimals": info["decimals"],
                  "balance_raw": info["balance_raw"]}
                 for s, info in colls_breakdown.items()
                 if info["value_usd"] >= min_usd and COLLATERAL_ADDRESSES.get(s)),
                key=lambda x: x["value_usd"], reverse=True,
            )[:5]
            if len(significants) >= 2:
                multi = self._build_multi(
                    market, market_name, significants, borrower,
                    base_token_addr, comet_addr, base_asset, base_decimals,
                    base_price, store_front,
                )
                if multi is not None:
                    return multi

        # Single-asset path (dominant collateral).
        dom_sym = record["collateral_symbol"]
        dom_info = colls_breakdown.get(dom_sym, {})
        coll_usd = dom_info.get("value_usd", record.get("collateral_usd", 0.0))
        return self._build_single(
            market_name, dom_sym, COLLATERAL_ADDRESSES.get(dom_sym, ""),
            coll_usd, dom_info.get("decimals", record.get("dominant_coll_decimals", 18)),
            record.get("debt_usd", 0.0), borrower,
            base_token_addr, comet_addr, base_asset, base_decimals, base_price, store_front,
        )

    def _build_single(self, market_name, sym, coll_addr, coll_usd, coll_dec, borrow_usd,
                      borrower, base_token_addr, comet_addr, base_asset, base_decimals,
                      base_price, store_front) -> bytes:
        from analysis.calldata_encoder import encode_liquidate_compound
        from analysis.profit_router import select_best_route
        from cache.price_cache import get_price
        from web3 import Web3

        if not base_token_addr or not coll_addr:
            raise ValueError(f"compound single: missing token addr (base={base_asset}, coll={sym})")

        asset_lcf = _LIQUIDATE_COLLATERAL_FACTORS.get(sym, 0.80)
        discount_factor = store_front * (1.0 - asset_lcf)
        flash_usd = coll_usd * (1.0 - discount_factor) * 1.02
        flash_raw = int(flash_usd / base_price * (10 ** base_decimals))
        # Never flash more than the borrow (avoids paying FL fee on undeployable capital).
        if borrow_usd > 0:
            flash_raw = min(flash_raw, int(borrow_usd / base_price * (10 ** base_decimals) * 1.005))
        if flash_raw <= 0:
            raise ValueError("compound single: non-positive flash amount")

        route = select_best_route(
            collateral_asset=Web3.to_checksum_address(coll_addr),
            collateral_symbol=sym,
            debt_asset=Web3.to_checksum_address(base_token_addr),
            debt_symbol=base_asset,
            collateral_received_usd=coll_usd,
        )
        swap_path = route["swap_path"]

        min_profit_usd = float(getattr(config, "COMPOUND_MIN_PROFIT_USD", 3.0))
        min_profit_wei = int((min_profit_usd / base_price) * (10 ** base_decimals))
        deadline = int(time.time()) + int(getattr(config, "TX_DEADLINE_SEC", 30))

        coll_price = get_price(sym) or 0.0
        if coll_price > 0 and (1.0 - discount_factor) > 0:
            expected_coll_usd = (flash_raw / (10 ** base_decimals) * base_price) / (1.0 - discount_factor)
            min_coll_wei = int((expected_coll_usd / coll_price) * 0.95 * (10 ** coll_dec))
        else:
            min_coll_wei = 0

        return encode_liquidate_compound(
            comet=comet_addr, base_token=base_token_addr, borrower=borrower,
            collateral_asset=coll_addr, flash_amount_wei=flash_raw, swap_path=swap_path,
            min_profit_wei=min_profit_wei, deadline=deadline, min_collateral_wei=min_coll_wei,
        )

    def _build_multi(self, market, market_name, significants, borrower, base_token_addr,
                     comet_addr, base_asset, base_decimals, base_price, store_front):
        from analysis.calldata_encoder import encode_liquidate_compound_multi
        from analysis.profit_router import select_best_route
        from cache.price_cache import get_price
        from web3 import Web3

        if not base_token_addr:
            return None

        coll_addrs, flash_amounts, swap_paths, min_collaterals_wei = [], [], [], []
        total_flash_raw = 0
        for s in significants:
            sym = s["symbol"]
            coll_usd = s["value_usd"]
            asset_lcf = _LIQUIDATE_COLLATERAL_FACTORS.get(sym, 0.80)
            discount_factor = store_front * (1.0 - asset_lcf)
            flash_usd_i = coll_usd * (1.0 - discount_factor) * 1.02
            flash_raw_i = int(flash_usd_i / base_price * (10 ** base_decimals))
            if flash_raw_i <= 0:
                continue
            try:
                route = select_best_route(
                    collateral_asset=Web3.to_checksum_address(s["address"]),
                    collateral_symbol=sym,
                    debt_asset=Web3.to_checksum_address(base_token_addr),
                    debt_symbol=base_asset,
                    collateral_received_usd=coll_usd,
                )
            except Exception:
                return None
            sp = route.get("swap_path")
            if not sp:
                return None
            coll_price_i = get_price(sym) or 0.0
            dec_i = s.get("decimals", 18)
            if coll_price_i > 0 and (1.0 - discount_factor) > 0:
                expected_coll_usd_i = flash_usd_i / (1.0 - discount_factor)
                min_coll_wei_i = int((expected_coll_usd_i / coll_price_i) * 0.95 * (10 ** dec_i))
            else:
                min_coll_wei_i = 0
            coll_addrs.append(s["address"])
            flash_amounts.append(flash_raw_i)
            swap_paths.append(sp)
            min_collaterals_wei.append(min_coll_wei_i)
            total_flash_raw += flash_raw_i

        if len(coll_addrs) < 2:
            return None

        min_profit_usd = float(getattr(config, "COMPOUND_MIN_PROFIT_USD", 3.0))
        min_profit_wei = int((min_profit_usd / base_price) * (10 ** base_decimals))
        deadline = int(time.time()) + int(getattr(config, "TX_DEADLINE_SEC", 30))
        try:
            return encode_liquidate_compound_multi(
                comet=comet_addr, base_token=base_token_addr, borrower=borrower,
                collateral_assets=coll_addrs, flash_amounts=flash_amounts,
                swap_paths=swap_paths, flash_amount_wei=total_flash_raw,
                min_profit_wei=min_profit_wei, deadline=deadline,
                min_collaterals_wei=min_collaterals_wei,
            )
        except Exception:
            return None
