"""FIX-CORR-DEEP-VERIFY (2026-06-12): on-chain HF verify для deep corr-fires.

Корень (форензика ночи 06-12): corr_onchain_not_liq guard структурно не ловит
заражённый corr_ratio_liq (делит on-chain ratio на тот же _crl_v). Ночь 03:44:
weETH/WETH model hf=0.957, Aave HF=1.010 — фантом стрельнул, т.к. «глубокий»
ratio (<0.995) пропускал borderline-verify, а CRL-DIVERGE требует свежий onchain_hf.
Фикс: ЛЮБАЯ corr-fire без свежего on-chain HF<1 требует getUserAccountData.

См. docs/fixes/2026-06-11_BUG_CORR_REVERSE_FALSE_POSITIVE.md.
"""
import time
from unittest.mock import patch

import pytest

import workers.sniper_gates as sg
from conftest import gates_open, make_position, run, BORROWER, ACCOUNT, CONTRACT_ADDR, ORACLE_PRICE


def _run_corr(*, ratio_hf=0.957, onchain_hf=0.0, onchain_hf_age=999.0,
              onchain_ratio=None, borderline_cache=None, **gate_kw) -> bool:
    """Гоним weETH/WETH corr-fire через _try_execute_aio с управляемым окружением."""
    from workers.sniper_gates import _try_execute_aio
    pos = make_position(collateral_symbol="weETH", debt_symbol="WETH",
                        corr_ratio_liq=1.10)
    pos.onchain_hf = onchain_hf
    pos.onchain_hf_at = time.time() - onchain_hf_age
    pos.onchain_hf_sub1_since = 0.0
    if onchain_hf > 0 and onchain_hf < 1.0 and onchain_hf_age < 1.0:
        pos.onchain_hf_sub1_since = time.time() - 5.0  # для sweeper-кейса

    sg._corr_borderline_hf_cache.pop(BORROWER, None)
    if borderline_cache is not None:
        sg._corr_borderline_hf_cache[BORROWER] = (borderline_cache, time.time())

    async def _aio():
        with gates_open(ws_lead_ms=0.0, **gate_kw):
            with patch("workers.sniper_gates.is_correlated_debt_pair", return_value=True), \
                 patch("workers.sniper_gates._corr_ratio_hf", return_value=ratio_hf), \
                 patch("workers.sniper_gates._get_onchain_ratio", return_value=onchain_ratio), \
                 patch("workers.sniper_gates._submit_corr_borderline_check_aio", return_value=None):
                return await _try_execute_aio(
                    BORROWER, pos, "weETH", "WETH",
                    ORACLE_PRICE, 0.96, time.time(),
                    ACCOUNT, CONTRACT_ADDR, 0.0,
                    oracle_confirmed=True,   # пропускаем corr_http/ws confirm-гейты
                )
    return run(_aio())


class TestCorrDeepVerify:
    def test_incident_0344_deep_ratio_stale_hf_blocked(self):
        """Сценарий 03:44: deep ratio 0.957 + onchain_hf несвежий + нет кэша →
        блок до on-chain проверки (corr_deep_unverified)."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.0,
                         onchain_ratio=None, borderline_cache=None) is False
        assert sg._skip_counts.get("corr_deep_unverified") == 1

    def test_cached_hf_above_1_blocked(self):
        """Кэш getUserAccountData показал HF≥1.0 → corr_deep_not_liq."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.0,
                         borderline_cache=1.010) is False
        assert sg._skip_counts.get("corr_deep_not_liq") == 1

    def test_cached_hf_below_1_fires(self):
        """Кэш HF<1.0 (Aave подтвердил ликвидабельность) → fire проходит."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.0,
                         borderline_cache=0.98) is True

    def test_fresh_onchain_hf_below_1_fires_without_verify(self):
        """Свежий onchain_hf<1.0 = это и есть Aave HF → fire без verify (не тормозим).

        FIX-REVERSE-GUARD-BYPASS (2026-06-25): доверие к свежему onchain_hf теперь
        требует хотя бы один живой on-chain ratio-guard (_on_r или _on_r_d) — иначе
        corr_deep_unverified. Тест обновлён: подаём on-chain ratio (weETH getRatio).
        CRL_DIVERGE скорректирует corr_ratio_liq = _on_r/hf_oc, guard пропустит."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.985, onchain_hf_age=2.0,
                         onchain_ratio=(1.05, time.time()),
                         borderline_cache=None) is True

    def test_fresh_onchain_hf_without_ratio_guard_requires_verify(self):
        """FIX-REVERSE-GUARD-BYPASS (2026-06-25): свежий onchain_hf<1.0 БЕЗ единого
        on-chain ratio-guard (оба _on_r/_on_r_d недоступны — RPC-сбой/старт) →
        stale onchain_hf не доверяем, требуем getUserAccountData."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.985, onchain_hf_age=2.0,
                         onchain_ratio=None, borderline_cache=None) is False
        assert sg._skip_counts.get("corr_deep_unverified") == 1

    def test_fresh_onchain_hf_above_1_blocked_by_crl_diverge(self):
        """Свежий onchain_hf≥1.0 → CRL-DIVERGE + corr_onchain_not_liq блокируют выше
        (фантом не доходит до deep-verify)."""
        # _on_r нужен для corr_onchain_not_liq; задаём on-chain ratio
        assert _run_corr(ratio_hf=0.957, onchain_hf=1.010, onchain_hf_age=2.0,
                         onchain_ratio=(1.0739, time.time()),
                         borderline_cache=None) is False
        assert sg._skip_counts.get("corr_onchain_not_liq") == 1

    def test_sweeper_bypasses_deep_verify(self):
        """Sweeper (onchain_hf<1 ≥2 блока) обходит весь oracle-блок → fire."""
        assert _run_corr(ratio_hf=0.957, onchain_hf=0.97, onchain_hf_age=0.5,
                         borderline_cache=None) is True
