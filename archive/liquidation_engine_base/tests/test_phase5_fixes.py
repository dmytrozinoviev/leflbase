"""Тесты Фазы 5 аудита пролива 2026-06-05 (FIX-5.1 / 5.2 / 5.4).

5.1 — same-asset пары: гейт same_asset_needs_onchain (fire только по подтверждённому
      on-chain HF<1, sweeper-доктрина) + round-trip маршрут coll→X→coll.
5.2 — partial liquidation: корреляционный depth-множитель в UniV3-fallback LST-ветки
      (кейс кита $40k weETH/WETH) + estimated_hf fallback на health_factor.
5.4 — batch corr-пары: per-member Gate 11 ratio-логика (_batch_corr_member_ok).
"""
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
from conftest import (
    make_position, gates_open, run,
    BORROWER, ACCOUNT, CONTRACT_ADDR, ORACLE_PRICE,
)


# ── FIX-5.1: same-asset гейт ──────────────────────────────────────────────────

class TestSameAssetGate:
    def _run_same_asset(self, pos, **gate_kw):
        from workers.sniper_gates import _try_execute_aio

        async def _inner():
            with gates_open(**gate_kw):
                return await _try_execute_aio(
                    BORROWER, pos, "WETH", "WETH",
                    ORACLE_PRICE, 0.999, time.time(),
                    ACCOUNT, CONTRACT_ADDR, 0.0,
                )
        return run(_inner())

    def test_same_asset_blocked_without_onchain_hf(self):
        from workers import sniper_gates as sg
        sg._skip_counts.clear()
        pos = make_position(collateral_symbol="WETH", debt_symbol="WETH")
        assert self._run_same_asset(pos) is False
        assert sg._skip_counts.get("same_asset_needs_onchain", 0) >= 1, \
            "FIX-5.1: same-asset без подтверждённого on-chain HF<1 должен блокироваться"

    def test_same_asset_fires_with_sweeper_confirmed(self):
        # Подтверждённый on-chain HF<1 (свежий, ≥2 блока) → sweeper-путь, fire.
        pos = make_position(collateral_symbol="WETH", debt_symbol="WETH")
        now = time.time()
        pos.onchain_hf = 0.98
        pos.onchain_hf_at = now
        pos.onchain_hf_sub1_since = now - 5.0
        assert self._run_same_asset(pos) is True, \
            "FIX-5.1: same-asset со sweeper-подтверждением должен стрелять"

    def test_non_same_asset_unaffected(self):
        from workers import sniper_gates as sg
        sg._skip_counts.clear()
        pos = make_position()  # WETH/USDC default
        from workers.sniper_gates import _try_execute_aio

        async def _inner():
            with gates_open():
                return await _try_execute_aio(
                    BORROWER, pos, "WETH", "USDC",
                    ORACLE_PRICE, 0.999, time.time(),
                    ACCOUNT, CONTRACT_ADDR, 0.0,
                )
        assert run(_inner()) is True
        assert sg._skip_counts.get("same_asset_needs_onchain", 0) == 0


class TestSameAssetRouting:
    def test_multi_hop_round_trip_configured(self):
        from config import get_swap_path_info
        info = get_swap_path_info("WETH", "WETH")
        assert info["multihop"] is True
        assert info["fee1"] == 500 and info["fee2"] == 500
        info_usdt = get_swap_path_info("USDT", "USDT")
        assert info_usdt["multihop"] is True
        assert info_usdt["fee1"] == 100 and info_usdt["fee2"] == 100

    def test_select_best_route_encodes_round_trip(self):
        from analysis.profit_router import select_best_route
        from config import WETH_ADDRESS
        route = select_best_route(WETH_ADDRESS, "WETH", WETH_ADDRESS, "WETH", 10_000.0)
        # path: 20 (WETH) + 3 (fee) + 20 (USDC) + 3 (fee) + 20 (WETH) = 66 bytes
        assert len(route["swap_path"]) == 66
        assert route["swap_path"][:20] == bytes.fromhex(WETH_ADDRESS[2:].lower())
        assert route["swap_path"][-20:] == bytes.fromhex(WETH_ADDRESS[2:].lower())

    def test_is_same_asset_pair_helper(self):
        from config import is_same_asset_pair
        assert is_same_asset_pair("WETH", "WETH") is True
        assert is_same_asset_pair("USDT", "USDT") is True
        assert is_same_asset_pair("ARB", "ARB") is False   # не в SAME_ASSET_SYMBOLS
        assert is_same_asset_pair("WETH", "USDC") is False

    def test_simulate_profit_same_asset_not_shallow(self):
        # WETH/WETH $40k долга: depth-чек идёт по первой ноге round-trip (WETH/USDC,
        # сид $80M), а не по несуществующему пулу WETH/WETH.
        import analysis.profit_simulator as ps
        with patch.object(ps, "get_price", lambda s: 1800.0), \
             patch.object(ps, "get_gas_price", lambda: 0.02):
            result = ps.simulate_profit({
                "debt_balance_usd": 40_000.0,
                "liq_bonus": 0.05,
                "collateral_symbol": "WETH",
                "debt_symbol": "WETH",
                "health_factor": 0.99,
                "estimated_hf": 0.99,
                "collateral_balance_usd": 45_000.0,
            })
        assert result["pool_too_shallow"] is False
        assert result["expected_profit_usd"] > 0, \
            "бонус ~5% ≫ round-trip стоимости (2×fee + slippage)"


# ── FIX-5.2: partial liquidation ──────────────────────────────────────────────

class TestPartialLiquidationWhale:
    """Кейс кита 0x139c238D (weETH/WETH, debt $2.24M, 19× SKIP pool_too_shallow)."""

    def _simulate_whale(self, hf: float, pass_estimated: bool = True):
        import analysis.profit_simulator as ps
        liq_pair = {
            "debt_balance_usd": 2_240_000.0,
            "liq_bonus": 0.05,
            "collateral_symbol": "weETH",
            "debt_symbol": "WETH",
            "health_factor": hf,
            "collateral_balance_usd": 2_400_000.0,
        }
        if pass_estimated:
            liq_pair["estimated_hf"] = hf
        with patch.object(ps, "get_price", lambda s: 1800.0), \
             patch.object(ps, "get_gas_price", lambda: 0.02), \
             patch.object(ps, "get_aerodrome_weth_available", lambda s: 0.0), \
             patch.object(ps, "get_aerodrome_liq_tvl", lambda s: 0.0), \
             patch.object(ps, "get_pool_tvl", lambda c, d: 473_000.0), \
             patch.object(ps, "get_dex_pool_price", lambda *a: None):
            return ps.simulate_profit(liq_pair)

    def test_whale_partial_fires_with_corr_depth(self):
        # Aerodrome пуст (Fluid disabled §7-R P0), UniV3 TVL $473k. С corr-множителем ×20 (weETH/WETH):
        # depth = 473k×0.5×20×0.2 = $946k < trade $1.176M → partial на $946k.
        result = self._simulate_whale(hf=0.97)
        assert result["partial_liquidation"] is True, \
            "FIX-5.2: кит должен брать partial вместо полного skip"
        assert result["pool_too_shallow"] is False
        assert result["swap_venue"] == "uniswap", \
            "FIX-5.2: partial из UniV3-fallback не должен мимикрировать под split"
        # dtc срезан до ёмкости пула (945k/1.05 ≈ $901k), а не полные 50% ($1.12M)
        assert result["debt_to_cover_usd"] < 1_000_000.0
        assert result["expected_profit_usd"] > 0

    def test_partial_disallowed_below_095(self):
        # HF<0.95 → Aave V3.3 обязательная 100% ликвидация — partial ревертнул бы.
        result = self._simulate_whale(hf=0.90)
        assert result["partial_liquidation"] is False
        assert result["pool_too_shallow"] is True

    def test_estimated_hf_falls_back_to_health_factor(self):
        # decision_worker передаёт только health_factor (без estimated_hf):
        # fallback должен запретить partial при HF<0.95 (раньше дефолт 1.0 разрешал).
        result = self._simulate_whale(hf=0.90, pass_estimated=False)
        assert result["partial_liquidation"] is False, \
            "FIX-5.2: health_factor fallback должен блокировать partial при HF<0.95"


# ── FIX-5.4: batch corr per-member Gate 11 ────────────────────────────────────

class TestBatchCorrMemberOk:
    """_batch_corr_member_ok — per-member замена B-5 USD-gate для corr-пар."""

    @staticmethod
    def _member_ok(pos, *, oracle_prices=None, **kw):
        from workers import sniper_gates as sg
        prices = oracle_prices or {"weETH": 1.0 * 1800, "WETH": 1800.0}
        defaults = dict(http_c=prices["weETH"], http_d=prices["WETH"],
                        onchain_ratio=0.0, usd_guard_p=0.0)
        defaults.update(kw)
        with patch.object(sg, "get_oracle_price", side_effect=lambda s: prices.get(s)):
            return sg._batch_corr_member_ok(pos, "weETH", "WETH", **defaults)

    def _make_corr_pos(self, corr_ratio_liq: float = 1.02, liq_price: float = 1900.0,
                       onchain_hf: float = 0.98):
        import time as _t
        pos = make_position(
            collateral_symbol="weETH", debt_symbol="WETH",
            liq_price=liq_price, corr_ratio_liq=corr_ratio_liq,
        )
        # FIX-BATCH-CORR-DEEP-VERIFY: ratio-логику тестируем с независимым свежим
        # on-chain HF<1 (иначе deep-verify дропнул бы — см. отдельные тесты ниже).
        pos.onchain_hf = onchain_hf
        pos.onchain_hf_at = _t.time()
        return pos

    def test_liquidatable_member_passes(self):
        # ratio = 1.0 / 1.02 = 0.9804 < 0.995 (borderline) и < threshold → ok
        pos = self._make_corr_pos(corr_ratio_liq=1.02)
        assert self._member_ok(pos) is True

    def test_deep_verify_drops_without_fresh_onchain_hf(self):
        # FIX-BATCH-CORR-DEEP-VERIFY: ratio ok, но onchain_hf несвежий → дроп из batch
        # (фантом 03:44: model 0.98, Aave HF>1; single-path подхватит с async verify).
        import time as _t
        pos = self._make_corr_pos(corr_ratio_liq=1.02)
        pos.onchain_hf = 0.0          # нет подтверждения
        pos.onchain_hf_at = _t.time() - 999.0
        assert self._member_ok(pos) is False

    def test_deep_verify_drops_fresh_onchain_hf_above_1(self):
        # Свежий onchain_hf≥1.0 (Aave говорит не ликвидируема) → дроп, несмотря на ratio
        pos = self._make_corr_pos(corr_ratio_liq=1.02, onchain_hf=1.01)
        assert self._member_ok(pos) is False

    def test_no_corr_ratio_liq_drops(self):
        pos = self._make_corr_pos(corr_ratio_liq=0.0)
        assert self._member_ok(pos) is False

    def test_ratio_above_threshold_drops(self):
        # ratio = 1.0/0.999 = 1.001 ≥ HF_EXECUTION_THRESHOLD → дроп (C1: до фикса
        # USD-gate пропускал такие позиции в batch → not_liquidatable на весь TX)
        pos = self._make_corr_pos(corr_ratio_liq=0.999)
        assert self._member_ok(pos) is False

    def test_borderline_band_drops(self):
        # ratio 0.9960 ∈ [CORR_BORDERLINE_RATIO_MIN=0.995, 1.0) → batch дропает
        # (single-path для таких гоняет async getUserAccountData)
        pos = self._make_corr_pos(corr_ratio_liq=1.004)  # 1/1.004 = 0.99602
        assert self._member_ok(pos) is False

    def test_unconfirmed_http_drops(self):
        # Доктрина FIX-2.2: незасеянная HTTP-confirmed цена (0.0) блокирует
        pos = self._make_corr_pos(corr_ratio_liq=1.02)
        assert self._member_ok(pos, http_c=0.0) is False
        assert self._member_ok(pos, http_d=0.0) is False

    def test_onchain_ratio_guard_drops(self):
        # stEthPerToken ≥ corr_ratio_liq → Aave видит HF≥1 → дроп
        pos = self._make_corr_pos(corr_ratio_liq=1.02)
        assert self._member_ok(pos, onchain_ratio=1.03) is False
        assert self._member_ok(pos, onchain_ratio=1.0) is True  # 1.0/1.02 < 1

    def test_forward_usd_safety_guard(self):
        # debt=WETH (forward): usd_guard_p/liq_price ≥ 1.0005 → дроп
        pos = self._make_corr_pos(corr_ratio_liq=1.02, liq_price=1800.0)
        assert self._member_ok(pos, usd_guard_p=1801.0) is False   # 1801/1800 > 1.0005
        assert self._member_ok(pos, usd_guard_p=1799.0) is True    # ниже liq — ok


class TestBatchCorrLegConfirmation:
    """FIX-5.4: corr-batch требует HTTP-подтверждения ОБЕИХ ног (ws_lead<=0)."""

    @staticmethod
    def _run_batch(ws_lead_map):
        from workers import sniper_gates as sg
        batch = [
            (f"0x{i:040x}", make_position(
                collateral_symbol="weETH", debt_symbol="WETH",
                corr_ratio_liq=1.02), 100.0)
            for i in range(1, 4)
        ]
        async def _inner():
            with patch.object(sg, "get_ws_lead_ms",
                              side_effect=lambda s: ws_lead_map.get(s)):
                return await sg._try_execute_batch_aio(
                    batch, "weETH", "WETH",
                    ACCOUNT, CONTRACT_ADDR, time.time(),
                    oracle_confirmed=True,
                )
        return run(_inner())

    def test_ws_ahead_coll_leg_blocks_batch(self):
        assert self._run_batch({"weETH": 250.0, "WETH": 0.0}) is False

    def test_ws_ahead_debt_leg_blocks_batch(self):
        assert self._run_batch({"weETH": 0.0, "WETH": 250.0}) is False

    def test_unknown_ws_lead_blocks_batch(self):
        assert self._run_batch({"weETH": None, "WETH": 0.0}) is False

    def test_same_asset_batch_always_blocked(self):
        from workers import sniper_gates as sg
        batch = [
            (f"0x{i:040x}", make_position(
                collateral_symbol="WETH", debt_symbol="WETH"), 100.0)
            for i in range(1, 4)
        ]
        async def _inner():
            return await sg._try_execute_batch_aio(
                batch, "WETH", "WETH",
                ACCOUNT, CONTRACT_ADDR, time.time(),
                oracle_confirmed=True,
            )
        assert run(_inner()) is False
