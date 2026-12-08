"""MWC (13.11, USDC→USDC 0x57a3, рынок mUSDC занят на 99.99–100%): пара в одном рынке при сухом рынке — погашение
урезается до r ≤ кэш·FRAC/(k−1) (было: «нулевой размер»); кэш 0 — по-прежнему нечего брать (флешем — никак)."""
from dataclasses import replace

import config
from analysis.moonwell_hf import EXP, AccountState, MarketState, liquidation_quote

M = "0x" + "ed" * 20          # mUSDC
WHO = "0x" + "57" * 20
LI, CF = 108 * 10 ** 16, 5 * 10 ** 17


def _mk(cash_usd: float) -> MarketState:
    # USDC 6 знаков, цена 1e30 ($1), курс mToken 2e14 (1 mUSDC = 0.0002 USDC·1e6/1e8 …), доля протокола 3%
    return MarketState(m=M, decimals=6, cf=88 * 10 ** 16, price=10 ** 30, exchange_rate=2 * 10 ** 14,
                       total_borrows=7_165_000 * 10 ** 6, borrow_index=EXP, total_reserves=0, reserve_factor=0,
                       cash=int(cash_usd * 10 ** 6), total_supply=10 ** 18, protocol_seize_share=3 * 10 ** 16)


def _acc() -> AccountState:
    # долг $4,450 USDC, залог mUSDC на $4,700 (по курсу 2e14: 4700e6·1e18/2e14 = 2.35e13 mToken)
    return AccountState(a=WHO, assets_in=(M,), m_balance={M: 4_700 * 10 ** 6 * EXP // (2 * 10 ** 14)},
                        borrow={M: 4_450 * 10 ** 6}, borrow_index_at={M: EXP})


def test_dry_same_market_sizes_to_cash():
    mk = _mk(16.96)                                       # 05:00: кэш $16.96
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    assert q["limit"] == 2 and q["repay"] > 0
    assert q["redeem"] <= mk.cash + q["repay"]           # контракт: redeem ≤ getCash() + наше погашение
    profit = (q["redeem"] - q["repay"]) / 1e6
    assert 0 < profit <= 16.96                            # прибыль ≈ кэш рынка (× запас)
    assert q["repay"] < 2_225 * 10 ** 6                  # меньше close factor


def test_zero_cash_still_nothing():
    mk = _mk(0.0)                                         # 05:38: кэш $0 — брали своим капиталом
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    assert q["limit"] == 3 and q["repay"] == 0


def test_enough_cash_full_close_factor():
    mk = _mk(424.23)                                      # 03:54: кэш $424 — close factor целиком влезает? нет: k−1≈4.8%
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    full = CF * 4_450 * 10 ** 6 // EXP
    assert q["repay"] == full or q["redeem"] <= mk.cash + q["repay"]


def test_frac_margin(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_SAME_MARKET_CASH_FRAC", 0.5, raising=False)
    mk = _mk(16.96)
    q = liquidation_quote(_acc(), mk, mk, close_factor=CF, liquidation_incentive=LI)
    assert (q["redeem"] - q["repay"]) / 1e6 <= 16.96 * 0.5 + 0.01
