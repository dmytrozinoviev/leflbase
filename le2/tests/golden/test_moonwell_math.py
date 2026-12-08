"""Золотые векторы Moonwell (v1 test_mw_l2_book_2026_10_13; приёмка v1 по цепи — 1585/1585 до единицы)."""
from protocols.moonwell.math import EXP, AccountState, MarketState, liquidation_quote, liquidity, seize_tokens

M_A, M_B, WHO = "0x" + "a1" * 20, "0x" + "b2" * 20, "0x" + "cc" * 20


def markets():
    a = MarketState(m=M_A, decimals=18, cf=8 * 10 ** 17, price=2000 * EXP, exchange_rate=2 * 10 ** 26,
                    borrow_index=EXP, accrual_ts=1000, cash=10 ** 21, total_supply=5 * 10 ** 12)
    b = MarketState(m=M_B, decimals=6, cf=8 * 10 ** 17, price=10 ** 30, exchange_rate=2 * 10 ** 14, borrow_index=EXP,
                    accrual_ts=1000, borrow_rate=10 ** 9, total_borrows=10 ** 12, total_reserves=10 ** 9,
                    reserve_factor=10 ** 17, cash=10 ** 12, total_supply=10 ** 16)
    return {M_A: a, M_B: b}


def acc(m_bal=10 ** 11, debt=30_000 * 10 ** 6):
    return AccountState(a=WHO, assets_in=(M_A, M_B), m_balance={M_A: m_bal}, borrow={M_B: debt}, borrow_index_at={M_B: EXP})


def test_liquidity_matches_comptroller_integer_formula():
    mk = markets()
    ttd = (8 * 10 ** 17 * 2 * 10 ** 26 // EXP) * (2000 * EXP) // EXP
    sum_c, sum_b = ttd * 10 ** 11 // EXP, 10 ** 30 * 30_000 * 10 ** 6 // EXP
    assert liquidity(acc(), mk) == (sum_c - sum_b, 0) and sum_c - sum_b == 2_000 * EXP
    assert liquidity(acc(), mk, prices={M_A: 1800 * EXP}) == (0, 30_000 * EXP - 28_800 * EXP)   # ожидающая цена


def test_accrue_matches_compound():
    b = markets()[M_B]
    x = b.accrued(1010)
    interest = 10 ** 9 * 10 * 10 ** 12 // EXP
    assert x.total_borrows == 10 ** 12 + interest and x.total_reserves == 10 ** 17 * interest // EXP + 10 ** 9
    assert x.exchange_rate == (10 ** 12 + x.total_borrows - x.total_reserves) * EXP // 10 ** 16
    assert b.accrued(1000) is b


def test_interest_crossing_visible_only_with_pair_accrual():
    mk = markets()
    mk[M_B].borrow_rate = 10 ** 12
    a = acc(debt=31_990 * 10 ** 6)
    assert liquidity(a, mk)[1] == 0 and liquidity(a, mk, accrue=(M_B,), ts=4600)[1] > 0


def test_seize_and_quote_limits():
    mk = markets()
    li = 11 * 10 ** 17
    s = seize_tokens(10 ** 9, mk[M_B], mk[M_A], li)
    assert s == (li * 10 ** 30 // EXP) * EXP // (2000 * EXP * 2 * 10 ** 26 // EXP) * 10 ** 9 // EXP
    q = liquidation_quote(acc(), mk[M_B], mk[M_A], close_factor=5 * 10 ** 17, liquidation_incentive=li)
    assert q["repay"] == 15_000 * 10 ** 6 and q["limit"] == 0 and q["ours"] == q["seize"] - q["seize"] * 3 // 100
    small = liquidation_quote(acc(m_bal=10 ** 9), mk[M_B], mk[M_A], close_factor=5 * 10 ** 17, liquidation_incentive=li)
    assert small["limit"] == 1 and small["seize"] <= 10 ** 9      # упёрлись в залог заёмщика
    assert liquidation_quote(acc(m_bal=0), mk[M_B], mk[M_A], close_factor=5 * 10 ** 17,
                             liquidation_incentive=li)["limit"] == 3
