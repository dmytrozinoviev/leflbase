"""
L2 MW-L (13.10): книга Moonwell и модель HF Compound v2 — офлайн.

Приёмка по цепи (M2) — scripts/mw_l2_accept.py на сервере (1 585 / 1 585 до единицы, docs/2026-10_MOONWELL/runs/
mw_l2_accept_20261013_0719.txt). Здесь — формулы, разбор событий и двухфазный refresh на подставном Multicall3.
"""

from __future__ import annotations

from eth_abi import decode, encode

from analysis.moonwell_hf import EXP, AccountState, MarketState, liquidation_quote, liquidity, seize_tokens
from services import moonwell_book as mb

M_A = "0x" + "a1" * 20     # залог
M_B = "0x" + "b2" * 20     # долг
WHO = "0x" + "cc" * 20


def _markets():
    # залог: ETH-подобный (dec 18, $2000), mToken 8 знаков, er 2e26 → 1e8 mToken = 0.02 ETH; долг: USDC-подобный
    a = MarketState(m=M_A, decimals=18, cf=8 * 10 ** 17, price=2000 * EXP, exchange_rate=2 * 10 ** 26,
                    borrow_index=EXP, accrual_ts=1000, borrow_rate=0, total_borrows=0, total_reserves=0,
                    reserve_factor=0, cash=10 ** 21, total_supply=5 * 10 ** 12)
    b = MarketState(m=M_B, decimals=6, cf=8 * 10 ** 17, price=10 ** 30, exchange_rate=2 * 10 ** 14,
                    borrow_index=EXP, accrual_ts=1000, borrow_rate=10 ** 9, total_borrows=10 ** 12,
                    total_reserves=10 ** 9, reserve_factor=10 ** 17, cash=10 ** 12, total_supply=10 ** 16)
    return {M_A: a, M_B: b}


def _acc(m_bal=10 ** 8, debt=1_500 * 10 ** 6):
    # 1e11 mToken × er 2e26 / 1e18 = 20 ETH = $40k залога
    return AccountState(a=WHO, assets_in=(M_A, M_B), m_balance={M_A: m_bal}, borrow={M_B: debt},
                        borrow_index_at={M_B: EXP})


def test_liquidity_matches_comptroller_integer_formula():
    mk = _markets()
    acc = _acc(m_bal=10 ** 11, debt=30_000 * 10 ** 6)
    # руками: tokensToDenom = (cf·er/1e18)·price/1e18; sumC = ttd·bal/1e18; sumB = price·borrow/1e18
    ttd = (8 * 10 ** 17 * 2 * 10 ** 26 // EXP) * (2000 * EXP) // EXP
    sum_c = ttd * 10 ** 11 // EXP
    sum_b = 10 ** 30 * 30_000 * 10 ** 6 // EXP
    assert liquidity(acc, mk) == (sum_c - sum_b, 0)          # $32k − $30k = +$2k
    assert sum_c - sum_b == 2_000 * EXP


def test_shortfall_and_pending_price():
    mk = _markets()
    acc = _acc(m_bal=10 ** 11, debt=30_000 * 10 ** 6)
    liq, sf = liquidity(acc, mk, prices={M_A: 1800 * EXP})   # ожидающая цена залога ниже
    assert liq == 0 and sf == 30_000 * EXP - 28_800 * EXP


def test_accrue_matches_compound_accrue_interest():
    b = _markets()[M_B]
    x = b.accrued(1010)
    sif = 10 ** 9 * 10
    interest = sif * 10 ** 12 // EXP
    assert x.total_borrows == 10 ** 12 + interest
    assert x.total_reserves == 10 ** 17 * interest // EXP + 10 ** 9
    assert x.borrow_index == sif * EXP // EXP + EXP
    assert x.exchange_rate == (10 ** 12 + x.total_borrows - x.total_reserves) * EXP // 10 ** 16
    assert b.accrued(1000) is b                               # тот же ts — без изменений


def test_interest_crossing_visible_only_with_pair_accrual():
    mk = _markets()
    mk[M_B].borrow_rate = 10 ** 12                            # 1e-6/с
    acc = _acc(m_bal=10 ** 11, debt=31_990 * 10 ** 6)          # +$10 до порога
    assert liquidity(acc, mk)[1] == 0
    liq, sf = liquidity(acc, mk, accrue=(M_B,), ts=1000 + 3600)  # +0.36% долга ≈ $115
    assert liq == 0 and sf > 0


def test_seize_tokens_formula():
    mk = _markets()
    li = 11 * 10 ** 17
    repay = 1_000 * 10 ** 6
    num = li * mk[M_B].price // EXP
    den = mk[M_A].price * mk[M_A].exchange_rate // EXP
    assert seize_tokens(repay, mk[M_B], mk[M_A], li) == (num * EXP // den) * repay // EXP


def test_quote_clamps_like_contract():
    li, cf = 11 * 10 ** 17, 5 * 10 ** 17
    # залог $400k, долг $40k: close factor $20k → seize $22k — ограничивает close factor
    mk2 = _markets()
    acc2 = _acc(m_bal=10 ** 12, debt=40_000 * 10 ** 6)
    q2 = liquidation_quote(acc2, mk2[M_B], mk2[M_A], close_factor=cf, liquidation_incentive=li)
    assert q2["limit"] == 0 and q2["repay"] == 20_000 * 10 ** 6
    # кэш залога 1 ETH ($2k) → урезка по кэшу
    mk2[M_A].cash = EXP
    q3 = liquidation_quote(acc2, mk2[M_B], mk2[M_A], close_factor=cf, liquidation_incentive=li)
    assert q3["limit"] == 2 and q3["redeem"] <= EXP and q3["repay"] < 2_000 * 10 ** 6
    mk2[M_A].cash = 0
    assert liquidation_quote(acc2, mk2[M_B], mk2[M_A], close_factor=cf, liquidation_incentive=li)["limit"] == 3


def test_quote_limit_one_when_collateral_short():
    mk = _markets()
    acc = _acc(m_bal=10 ** 10, debt=40_000 * 10 ** 6)          # залог $4k, close factor $20k
    q = liquidation_quote(acc, mk[M_B], mk[M_A], close_factor=5 * 10 ** 17, liquidation_incentive=11 * 10 ** 17)
    assert q["limit"] == 1 and q["seize"] < 10 ** 10 and q["repay"] > 0


# ── события ──────────────────────────────────────────────────────────────────

def _book():
    b = mb.MoonwellBook(call=lambda *a: b"")
    b.markets = _markets()
    return b


def _log(name, words=(), topics=()):
    data = "0x" + "".join(w[2:].rjust(64, "0") if isinstance(w, str) else hex(w)[2:].rjust(64, "0") for w in words)
    return {"topics": [mb.EV[name]] + list(topics), "data": data}


def test_borrow_adds_new_borrower_redeem_of_stranger_ignored():
    b = _book()
    assert b.apply_log(_log("Borrow", (WHO, 1, 1, 1))) == [WHO]
    assert WHO in b.accounts and WHO in b.dirty
    stranger = "0x" + "dd" * 20
    assert b.apply_log(_log("Redeem", (stranger, 1, 1))) == []
    assert stranger not in b.accounts


def test_dead_woken_by_mint_not_by_repay():
    b = _book()
    b.dead.add(WHO)
    assert b.apply_log(_log("RepayBorrow", ("0x" + "11" * 20, WHO, 1, 1, 1))) == []
    assert WHO in b.dead
    assert b.apply_log(_log("Mint", (WHO, 1, 1))) == [WHO]
    assert WHO not in b.dead and WHO in b.accounts


def test_transfer_and_liquidate_mark_known_accounts():
    b = _book()
    other = "0x" + "ee" * 20
    b.add([WHO, other])
    t = _log("Transfer", (5,), topics=("0x" + WHO[2:].rjust(64, "0"), "0x" + other[2:].rjust(64, "0")))
    assert sorted(b.apply_log(t)) == sorted([WHO, other])
    b.dirty.clear()
    assert b.apply_log(_log("LiquidateBorrow", (other, WHO, 1, M_A, 1))) == [other, WHO]


# ── refresh: две фазы на подставном Multicall3 ───────────────────────────────

def _fake_mc(state):
    """Отвечает на aggregate3: getAssetsIn и getAccountSnapshot из state {addr: {m: (bal, borrow)}}."""
    agg = mb._sel("aggregate3((address,bool,bytes)[])")

    def call(to, data, block):
        assert to == mb.MULTICALL3 and data[:4] == agg
        calls = decode(["(address,bool,bytes)[]"], data[4:])[0]
        out = []
        for target, _, cd in calls:
            a = "0x" + cd[16:36].hex()
            if cd[:4] == mb.S_ASSETS_IN:
                out.append((True, encode(["address[]"], [list(state[a])])))
            elif cd[:4] == mb.S_SNAPSHOT:
                bal, bor = state[a][target.lower()]
                out.append((True, encode(["uint256"] * 4, [0, bal, bor, 2 * 10 ** 26])))
            else:
                out.append((False, b""))
        return encode(["(bool,bytes)[]"], [out])

    return call


def test_refresh_two_phase_reads_only_assets_in():
    state = {WHO: {M_A: (10 ** 11, 0), M_B: (0, 30_000 * 10 ** 6)}}
    b = mb.MoonwellBook(call=_fake_mc(state))
    b.markets = _markets()
    b.add([WHO])
    b.dirty.add(WHO)
    assert b.refresh([WHO], 123) == 1
    st = b.accounts[WHO]
    assert set(st.assets_in) == {M_A, M_B}
    assert st.m_balance == {M_A: 10 ** 11} and st.borrow == {M_B: 30_000 * 10 ** 6}
    assert WHO not in b.dirty and st.block == 123
    assert b.stats["subcalls"] == 1 + 2                       # getAssetsIn + 2 снимка, не 2 + 21
    assert b.liquidity_of(WHO) == (2_000 * EXP, 0)
    assert b.tiers()["warm"] == [WHO]                        # HF 32k/30k = 1.067
