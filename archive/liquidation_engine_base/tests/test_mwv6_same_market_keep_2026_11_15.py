"""MWV6 (15.11, USDC→USDC 0x86894b45 $3 551 при кэше mUSDC $0.0018): с контрактом V6 один рынок на сухом рынке —
погашение на весь close factor, redeem плана = полный (премия в mTokens, контракт держит остаток); без флага — как MWC."""
import config
from analysis.moonwell_hf import EXP, liquidation_quote
from tests.test_mwc_same_market_cash_2026_11_13 import CF, LI, _acc, _mk


def test_v6_zero_cash_full_close_factor(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V6", True, raising=False)
    mk = _mk(0.0018)
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    full = CF * 4_450 * 10 ** 6 // EXP
    assert q["limit"] == 4 and q["repay"] == full
    bonus = (q["redeem"] - q["repay"]) / 1e6
    assert 100 < bonus < 200                       # 2 225 × (1.08 × 0.97 − 1) ≈ $106


def test_v6_flag_off_is_old_behaviour(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V6", False, raising=False)
    mk = _mk(0.0)
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    assert q["repay"] == 0 and q["limit"] == 3


def test_v6_other_market_still_cash_clamped(monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V6", True, raising=False)
    ml = _mk(1_000_000.0)
    mc = replace(_mk(0.0), m="0x" + "cb" * 20)
    acc = _acc()
    acc.m_balance[mc.m] = acc.m_balance.pop(ml.m)
    acc = replace(acc, assets_in=(ml.m, mc.m))
    q = liquidation_quote(acc, ml, mc, close_factor=CF, liquidation_incentive=LI)
    assert q["repay"] == 0                          # чужой рынок без кэша — нечего брать, как в V5
