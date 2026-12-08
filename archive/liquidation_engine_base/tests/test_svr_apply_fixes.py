"""Тесты фиксов по форензике ревёртов weETH/WETH 0x4B98 (2026-06-12).

FIX-SVR-APPLY:           Dual-фиды (WETH/WBTC/LINK/ARB/AAVE) применяют цену в AaveOracle
                         на 2-31s+ позже AnswerUpdated — fire только по ПРИМЕНЁННОЙ цене.
FIX-BORDERLINE-FALLBACK: fallback-пендинг (чужой фид) не подавляет borderline verify.
FIX-CRL-DIVERGE:         corr_ratio_liq самокорректируется инвариантом R_onchain/HF_onchain.
FIX-REVERTED-TRANSMIT:   реверт keeper transmit гасит фантомную pending-цену.

См. docs/fixes/2026-06-11_BUG_CORR_REVERSE_FALSE_POSITIVE.md (дополнение 2026-06-12).
"""
import time
from unittest.mock import patch

import pytest

from conftest import (
    gates_open, make_position, run,
    BORROWER, ACCOUNT, CONTRACT_ADDR, ORACLE_PRICE,
)


async def _run_pair_aio(coll: str, debt: str, pos, hf: float = 0.999, **gate_kw) -> bool:
    from workers.sniper_gates import _try_execute_aio
    with gates_open(**gate_kw):
        return await _try_execute_aio(
            BORROWER, pos, coll, debt,
            ORACLE_PRICE, hf, time.time(),
            ACCOUNT, CONTRACT_ADDR, 0.0,
        )


def _run_pair(*args, **kwargs) -> bool:
    return run(_run_pair_aio(*args, **kwargs))


class TestSvrApplyGate:
    """FIX-SVR-APPLY: coll-side гейт для DualAggregator-активов."""

    def test_dual_asset_fires_when_price_applied(self):
        """Применённая цена ниже liq (дефолт conftest = oracle) → fire идёт."""
        assert _run_pair("WETH", "USDC", make_position()) is True

    def test_dual_asset_blocked_when_price_not_applied(self):
        """AaveOracle ещё отдаёт старую цену выше liq → svr_price_not_applied."""
        import workers.sniper_gates as sg
        assert _run_pair("WETH", "USDC", make_position(),
                         applied_price=1805.0) is False   # 1805/1800 ≥ 0.9997
        assert sg._skip_counts.get("svr_price_not_applied") == 1

    def test_dual_asset_blocked_when_applied_unknown(self):
        """Нет свежего замера применённой цены → svr_applied_unknown (skip+retry)."""
        import workers.sniper_gates as sg
        from workers.sniper_gates import _try_execute_aio

        async def _aio():
            with gates_open():
                # патч ПОСЛЕ gates_open — перекрывает его applied_price-дефолт
                with patch("workers.sniper_gates._get_applied_price", return_value=None):
                    return await _try_execute_aio(
                        BORROWER, make_position(), "WETH", "USDC",
                        ORACLE_PRICE, 0.999, time.time(),
                        ACCOUNT, CONTRACT_ADDR, 0.0,
                    )

        assert run(_aio()) is False
        assert sg._skip_counts.get("svr_applied_unknown") == 1

    def test_non_dual_asset_not_gated(self):
        """GMX — обычный OCR2-фид: applied-гейт не применяется."""
        with patch("workers.sniper_gates._get_applied_price", return_value=None):
            assert _run_pair("GMX", "USDC", make_position(collateral_symbol="GMX")) is True

    def test_lst_composite_stable_pair_is_gated(self):
        """FIX-SVR-LST-COMPOSITE: weETH/USDC (LST коллатерал, стейбл долг, НЕ corr) —
        Aave-цена weETH наследует SVR-задержку WETH → Gate 12s ДОЛЖЕН применяться.
        applied выше liq → svr_price_not_applied (раньше зазор: weETH не в Dual-наборе)."""
        import workers.sniper_gates as sg
        assert _run_pair("weETH", "USDC", make_position(collateral_symbol="weETH"),
                         applied_price=1805.0) is False
        assert sg._skip_counts.get("svr_price_not_applied") == 1

    def test_lst_composite_fires_when_applied(self):
        """weETH/USDC: применённая цена ниже liq → fire (apply дошёл)."""
        assert _run_pair("weETH", "USDC", make_position(collateral_symbol="weETH")) is True


class TestAppliedPriceStepFunction:
    """FIX-A (2026-06-14, кейс WBTC svr_applied_unknown): applied-цена — step-функция.
    Store доверяем долго, пока scheduler жив и актив не в окне неопределённости apply."""

    def _set_store(self, asset: str, price: float, age_s: float):
        import cache.price_cache as pc
        pc._applied_oracle_price[asset] = (price, time.time() - age_s)

    def teardown_method(self):
        import cache.price_cache as pc
        pc._applied_oracle_price.pop("WBTC", None)

    def test_alive_returns_stale_store_value(self):
        """Scheduler жив, store 10s старый, не uncertain → возвращаем (старое TTL=1s
        вернуло бы None → svr_applied_unknown). Это и есть суть фикса."""
        import workers.sniper_gates as sg
        self._set_store("WBTC", 64001.33, age_s=10.0)
        with patch.object(sg, "applied_scheduler_alive", return_value=True), \
             patch.object(sg, "is_applied_uncertain", return_value=False):
            assert sg._get_applied_price("WBTC") == 64001.33

    def test_uncertain_window_blocks(self):
        """apply в процессе (apply_ts прошёл, цена не подтверждена) → None (честный блок)."""
        import workers.sniper_gates as sg
        self._set_store("WBTC", 64001.33, age_s=2.0)
        with patch.object(sg, "applied_scheduler_alive", return_value=True), \
             patch.object(sg, "is_applied_uncertain", return_value=True):
            assert sg._get_applied_price("WBTC") is None

    def test_dead_scheduler_falls_back_to_short_ttl(self):
        """Scheduler мёртв → деградация к fallback-TTL=2s: несвежий store → None,
        свежий (async-fetch только что подсеял) → возвращаем."""
        import workers.sniper_gates as sg
        self._set_store("WBTC", 64001.33, age_s=10.0)   # > 2s fallback
        with patch.object(sg, "applied_scheduler_alive", return_value=False):
            assert sg._get_applied_price("WBTC") is None
        self._set_store("WBTC", 64001.33, age_s=0.2)    # < 2s fallback
        with patch.object(sg, "applied_scheduler_alive", return_value=False):
            assert sg._get_applied_price("WBTC") == 64001.33

    def test_store_helpers_roundtrip(self):
        """price_cache: heartbeat + uncertain mark/clear работают."""
        from cache.price_cache import (
            set_applied_scheduler_heartbeat, applied_scheduler_alive,
            mark_applied_uncertain, clear_applied_uncertain, is_applied_uncertain,
        )
        set_applied_scheduler_heartbeat()
        assert applied_scheduler_alive(10.0) is True
        assert applied_scheduler_alive(0.0) is False
        assert is_applied_uncertain("WBTC") is False
        mark_applied_uncertain("WBTC")
        assert is_applied_uncertain("WBTC") is True
        clear_applied_uncertain("WBTC")
        assert is_applied_uncertain("WBTC") is False


class TestBorderlineFallback:
    """FIX-BORDERLINE-FALLBACK: _authoritative_pending."""

    def test_fallback_pending_is_not_authoritative(self):
        from workers.sniper_gates import _authoritative_pending
        with patch("workers.sniper_gates.is_oracle_pending", return_value=True), \
             patch("workers.sniper_gates.is_oracle_pending_fallback", return_value=True):
            assert _authoritative_pending("weETH") is False

    def test_real_pending_is_authoritative(self):
        from workers.sniper_gates import _authoritative_pending
        with patch("workers.sniper_gates.is_oracle_pending", return_value=True), \
             patch("workers.sniper_gates.is_oracle_pending_fallback", return_value=False):
            assert _authoritative_pending("weETH") is True

    def test_no_pending(self):
        from workers.sniper_gates import _authoritative_pending
        with patch("workers.sniper_gates.is_oracle_pending", return_value=False):
            assert _authoritative_pending("weETH") is False


class TestCrlDiverge:
    """FIX-CRL-DIVERGE: инцидент 0x4B98 — заражённый corr_ratio_liq чинится инвариантом."""

    def test_contaminated_crl_corrected_and_fire_blocked(self):
        """corr_ratio_liq занижен/завышен против R_onchain/HF_onchain → коррекция,
        затем corr_onchain_not_liq блокирует (on-chain HF=1.002 ≥ 1.0)."""
        import workers.sniper_gates as sg
        now = time.time()
        pos = make_position(collateral_symbol="weETH", debt_symbol="WETH",
                            corr_ratio_liq=1.01)   # ratio_hf=1/1.01≈0.990 — ниже borderline-band
        pos.onchain_hf = 1.002019
        pos.onchain_hf_at = now
        pos.onchain_hf_sub1_since = 0.0
        with patch("workers.sniper_gates._get_onchain_ratio",
                   return_value=(1.096787, now)):
            assert _run_pair("weETH", "WETH", pos, ws_lead_ms=0.0) is False
        assert sg._skip_counts.get("corr_onchain_not_liq") == 1
        assert pos.corr_ratio_liq == pytest.approx(1.096787 / 1.002019, rel=1e-9)

    def test_honest_crl_untouched(self):
        """Расхождение <0.1% — corr_ratio_liq не трогаем."""
        now = time.time()
        crl_honest = 1.096787 / 1.002019
        pos = make_position(collateral_symbol="weETH", debt_symbol="WETH",
                            corr_ratio_liq=crl_honest)
        pos.onchain_hf = 1.002019
        pos.onchain_hf_at = now
        pos.onchain_hf_sub1_since = 0.0
        with patch("workers.sniper_gates._get_onchain_ratio",
                   return_value=(1.096787, now)):
            _run_pair("weETH", "WETH", pos, ws_lead_ms=0.0)
        assert pos.corr_ratio_liq == pytest.approx(crl_honest, rel=1e-9)


class TestRevertedTransmit:
    """FIX-REVERTED-TRANSMIT: фантомная pending-цена гасится."""

    def test_clear_oracle_pending_price(self):
        from cache.price_cache import (
            set_oracle_pending_price, get_oracle_pending_price, clear_oracle_pending_price,
        )
        set_oracle_pending_price("WETH", 1668.4525)
        assert get_oracle_pending_price("WETH") == 1668.4525
        clear_oracle_pending_price("WETH")
        assert get_oracle_pending_price("WETH") is None
