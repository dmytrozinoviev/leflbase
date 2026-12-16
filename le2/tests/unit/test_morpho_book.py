"""Книга Morpho: события → дельты, чтение цепи пачкой, модель раунда без RPC, confirm под подменой, снимок."""
from eth_abi import encode

from oracle import aggregators as A
from protocols.morpho import book as B
from protocols.morpho import math as M
from tests.unit.fakes import FakeChain, addr_word, log, topic_addr, word

MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
LOAN, COLL, ORACLE, IRM, PROXY = ("0x" + x * 20 for x in ("a1", "c0", "0c", "1e", "f1"))
LLTV = 86 * 10 ** 16
MID = B.market_id(LOAN, COLL, ORACLE, IRM, LLTV)
ALICE, BOB, LIQ = ("0x" + x * 20 for x in ("0a", "0b", "99"))
TBA, TBS = 1_000_000 * 10 ** 6, 1_000_000 * 10 ** 12
PRICE = 60_000 * 10 ** 34                                        # 1e-8 BTC → 1e-6 USD: $60k
T = {n: t for t, n in B.EV.items()}


def chain(price=PRICE, answer=60_000 * 10 ** 8, pos=None):
    c = FakeChain()
    pos = pos or {}
    c.view(MORPHO, B.S_PARAMS, lambda a, s: encode(["address", "address", "address", "address", "uint256"],
                                                   [LOAN, COLL, ORACLE, IRM, LLTV]) if a.hex() == MID[2:] else None)
    c.view(MORPHO, B.S_MARKET, encode(["uint128"] * 6, [2 * TBA, 2 * TBS, TBA, TBS, 1000, 0]))
    c.view(MORPHO, B.S_POSITION, lambda a, s: word(0) + word(pos.get("0x" + a[44:64].hex(), (0, 0))[0])
           + word(pos.get("0x" + a[44:64].hex(), (0, 0))[1]))
    c.view(IRM, B.S_RATE, word(1_478_436_502))
    for tok, sym, dec in ((LOAN, "USDC", 6), (COLL, "cbBTC", 8)):
        c.view(tok, B.S_SYMBOL, encode(["string"], [sym]))
        c.view(tok, B.S_DECIMALS, word(dec))
    c.view(ORACLE, B.FEED_FNS[0][0], addr_word(PROXY))
    for sel, _e in B.FEED_FNS[1:]:
        c.view(ORACLE, sel, addr_word(B.ZERO))
    # оракул под подменой прокси отдаёт цену пропорционально ответу подмены (как настоящий MorphoChainlinkOracleV2)
    c.view(ORACLE, B.S_PRICE, lambda a, s: word(price * int(s[PROXY]["code"][36:100], 16) // answer if s else price))
    c.view(PROXY, B.S_LATEST_ANSWER, word(answer))
    return c


def shares_for(usd):
    return M.to_shares_up(usd * 10 ** 6, TBA, TBS)


async def make(pos):
    c = chain(pos=pos)
    b = B.MorphoBook(c, c.MC, MORPHO)
    b.add((MID, who) for who in pos)
    assert await b.load_markets(100) == 1
    await b.refresh(b.verify_batch(0), 100)
    await b.tick(100)
    return c, b


async def test_load_tick_refresh():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8), BOB: (shares_for(30_000), 10 ** 8)})
    m = b.markets[MID]
    assert (m.loan_sym, m.coll_sym, m.loan_dec, m.coll_dec) == ("USDC", "cbBTC", 6, 8)
    assert m.feeds == ((PROXY, 1),) and b.feed_proxies() == {PROXY} and m.price == PRICE
    assert (m.tba, m.tbs, m.rate, m.feed_ans) == (TBA, TBS, 1_478_436_502, {PROXY: 60_000 * 10 ** 8})
    assert len(b.pos) == 2 and not b.dirty and [w for _p, w in m.order] == [BOB, ALICE]   # по возрастанию порога
    assert abs(b.hf(MID, ALICE) - 60_000 * .86 / 50_000) < 1e-6
    assert m.tba_at(1000 + 3600) > m.tba                         # проценты доначисляются до момента выстрела


async def test_round_targets_without_rpc():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8), BOB: (shares_for(30_000), 10 ** 8)})
    n_calls = len(c.calls)
    assert b.round_targets({PROXY: 59_000 * 10 ** 8}) == []                       # 59k·0.86 = 50.74k > 50k
    t = b.round_targets({PROXY: 58_000 * 10 ** 8})                                # 49.88k < 50k → Alice
    assert [x["borrower"] for x in t] == [ALICE] and t[0]["hf"] < 1 and t[0]["bonus"] > 0
    assert t[0]["repaid_shares"] == b.pos[(MID, ALICE)].shares and t[0]["seized"] < 10 ** 8
    assert {x["borrower"] for x in b.round_targets({PROXY: 34_000 * 10 ** 8})} == {ALICE, BOB}
    assert b.round_targets({"0x" + "77" * 20: 1}) == [] and len(c.calls) == n_calls   # чужой фид; RPC не было
    assert b.markets[MID].price_under({PROXY: 0}) == 0                             # битый ответ — пересчёта нет


async def test_events_apply_deltas_and_new_borrower_is_seen_at_once():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    sh = shares_for(55_000)
    b.apply_log(log(MORPHO, [T["SupplyCollateral"], MID, topic_addr(LIQ), topic_addr(BOB)], word(10 ** 8), block=101))
    ev = b.apply_log(log(MORPHO, [T["Borrow"], MID, topic_addr(BOB), topic_addr(BOB)],
                         addr_word(BOB) + word(55_000 * 10 ** 6) + word(sh), block=101))
    assert ev["ev"] == "Borrow" and ev["borrower"] == BOB
    p = b.pos[(MID, BOB)]
    assert (p.shares, p.coll) == (sh, 10 ** 8) and (MID, BOB) in b.dirty
    # позиция ещё не перечитана и не в order — но цель раунда уже видна (touched)
    assert BOB in {x["borrower"] for x in b.round_targets({PROXY: 60_000 * 10 ** 8})}
    b.apply_log(log(MORPHO, [T["Repay"], MID, topic_addr(BOB), topic_addr(BOB)], word(1) + word(sh // 2), block=102))
    b.apply_log(log(MORPHO, [T["WithdrawCollateral"], MID, topic_addr(BOB), topic_addr(BOB)],
                    addr_word(BOB) + word(10 ** 7), block=102))
    assert (p.shares, p.coll) == (sh - sh // 2, 9 * 10 ** 7)
    ev = b.apply_log(log(MORPHO, [T["Liquidate"], MID, topic_addr(LIQ), topic_addr(BOB)],
                         word(700) + word(p.shares - 5) + word(10 ** 7) + word(3) + word(5), block=103, tx_idx=4))
    assert (ev["liquidator"], ev["repaid"], ev["seized"], ev["tx_idx"]) == (LIQ, 700, 10 ** 7, 4)
    assert (p.shares, p.coll) == (0, 8 * 10 ** 7)
    assert b.apply_log(log(LOAN, [T["Borrow"], MID, topic_addr(BOB), topic_addr(BOB)], word(0) * 3)) is None  # чужой адрес


async def test_refresh_is_truth_and_old_logs_do_not_double_apply():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    old = log(MORPHO, [T["Repay"], MID, topic_addr(ALICE), topic_addr(ALICE)], word(1) + word(10 ** 9), block=100)
    before = b.pos[(MID, ALICE)].shares
    b.apply_log(old)                                             # лог блока, который refresh уже видел
    assert b.pos[(MID, ALICE)].shares == before
    c.views[(MORPHO, B.S_POSITION)] = lambda a, s: word(0) * 3   # на цепи позиция закрыта
    await b.refresh(b.verify_batch(0), 105)
    assert (MID, ALICE) not in b.pos and ALICE not in b.by_market[MID] and not b.dirty


async def test_drift_is_counted_not_hidden():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    c.views[(MORPHO, B.S_POSITION)] = lambda a, s: word(0) + word(shares_for(40_000)) + word(10 ** 8)
    await b.refresh(b.verify_batch(10), 110)                     # событий не было, а цепь другая → пропущен лог
    assert b.stats["drift"] == 1 and b.pos[(MID, ALICE)].shares == shares_for(40_000)


async def test_unknown_market_and_snapshot_roundtrip():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    other = "0x" + "5e" * 32
    b.apply_log(log(MORPHO, [T["CreateMarket"], other], b""))
    assert other in b.new_markets
    assert await b.load_markets(101) == 0 and b.stats["bad_market"] == 1 and not b.new_markets   # параметры не прочитаны
    d = b.dump()
    b2 = B.MorphoBook(c, c.MC, MORPHO)
    assert b2.load(d) == 1 and b2.pos[(MID, ALICE)].shares == b.pos[(MID, ALICE)].shares
    assert b2.new_markets == {MID} and (MID, ALICE) in b2.dirty   # рынки и значения перечитаются с цепи
    b2.apply_log(log(MORPHO, [T["Repay"], MID, topic_addr(ALICE), topic_addr(ALICE)], word(1) + word(7), block=5))
    assert b2.pos[(MID, ALICE)].shares == b.pos[(MID, ALICE)].shares - 7   # дельты поверх снимка применяются


async def test_confirm_under_feed_override_one_call():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8), BOB: (shares_for(30_000), 10 ** 8)})
    n = len(c.calls)
    ans = {PROXY: 58_000 * 10 ** 8}
    res = await b.confirm([(MID, ALICE), (MID, BOB)], ans, 100, 1000, A.override_state(ans, 1000))
    assert res == {(MID, ALICE): True, (MID, BOB): False} and len(c.calls) == n + 1
    assert (await b.confirm([(MID, ALICE)], {}, 100, 1000))[(MID, ALICE)] is False        # без подмены — здорова


async def test_order_survives_interest_without_rebuild():
    """Ревью: проценты двигают пороги всех позиций одним множителем — order не пересобирается, цена приводится."""
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8), BOB: (shares_for(30_000), 10 ** 8)})
    m = b.markets[MID]
    order = m.order
    c.view(MORPHO, B.S_MARKET, encode(["uint128"] * 6, [2 * TBA, 2 * TBS, TBA * 103 // 100, TBS, 2000, 0]))   # +3% долга
    await b.tick(101)
    assert m.order is order and m.order_ref == (TBA, TBS) and m.tba == TBA * 103 // 100
    # Alice должна уже $51.5k: порог 51.5/0.86 = $59.88k → при 59.5k ликвидируема, хотя по старым суммам — нет
    assert [x["borrower"] for x in b.round_targets({PROXY: 59_500 * 10 ** 8})] == [ALICE]
    assert b.round_targets({PROXY: 59_950 * 10 ** 8}) == []


async def test_feed_used_twice_and_bad_market_retry():
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    m = b.markets[MID]
    m.feeds = ((PROXY, 2),)
    assert m.price_under({PROXY: 30_000 * 10 ** 8}) == PRICE // 4
    m.feeds = ((PROXY, -1),)
    assert m.price_under({PROXY: 30_000 * 10 ** 8}) == PRICE * 2
    other = "0x" + "5e" * 32
    b.add([(other, BOB)])
    await b.load_markets(101)
    b.apply_log(log(MORPHO, [T["Borrow"], other, topic_addr(BOB), topic_addr(BOB)], addr_word(BOB) + word(1) + word(1)))
    assert not b.new_markets                                     # битый рынок не дёргает чтение на каждом событии
    b.retry_bad()
    assert b.new_markets == {other}


async def test_log_during_read_is_not_overwritten_by_older_state():
    """Лог блока новее блока чтения пришёл, пока шло чтение: дельта не затирается, позиция перечитается (16.12)."""
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    key, sh0 = (MID, ALICE), shares_for(50_000)
    repay = log(MORPHO, [T["Repay"], MID, topic_addr(ALICE), topic_addr(ALICE)], word(1) + word(10 ** 9), block=111)
    b.dirty.add(key)

    def chain_at_110(a, s):                                      # ответ — состояние блока 110, а лог 111 уже в книге
        if not b.pos[key].seen:
            b.apply_log(repay)
        return word(0) + word(sh0) + word(10 ** 8)
    c.views[(MORPHO, B.S_POSITION)] = chain_at_110
    await b.refresh(b.verify_batch(0), 110)
    p = b.pos[key]
    assert p.shares == sh0 - 10 ** 9 and key in b.dirty and b.stats["stale_read"] == 1 and b.stats["drift"] == 0
    c.views[(MORPHO, B.S_POSITION)] = lambda a, s: word(0) + word(sh0 - 10 ** 9) + word(10 ** 8)
    await b.refresh(b.verify_batch(0), 112)                      # следующий проход: блок чтения ≥ лога — правда цепи
    assert p.shares == sh0 - 10 ** 9 and p.block == 112 and key not in b.dirty and b.stats["drift"] == 0


async def test_late_log_after_read_is_not_drift():
    """Чтение увидело событие раньше, чем пришёл его лог: drift снимается, дельта не применяется дважды."""
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    sh = shares_for(50_000) - 10 ** 9
    c.views[(MORPHO, B.S_POSITION)] = lambda a, s: word(0) + word(sh) + word(10 ** 8)
    await b.refresh(b.verify_batch(10), 110)                     # на цепи погашение блока 109, лога ещё нет
    assert b.stats["drift"] == 1
    b.apply_log(log(MORPHO, [T["Repay"], MID, topic_addr(ALICE), topic_addr(ALICE)], word(1) + word(10 ** 9),
                    block=109))
    assert b.stats["drift"] == 0 and b.stats["late_log"] == 1 and b.pos[(MID, ALICE)].shares == sh


async def test_late_log_after_drop_is_not_drift():
    """Чтение увидело закрытую позицию раньше лога (полное погашение): позиция ушла, опоздавший лог — late_log."""
    c, b = await make({ALICE: (shares_for(50_000), 10 ** 8)})
    sh = shares_for(50_000)
    c.views[(MORPHO, B.S_POSITION)] = lambda a, s: word(0) * 3
    await b.refresh(b.verify_batch(10), 110)
    assert b.stats["drift"] == 1 and (MID, ALICE) not in b.pos
    b.apply_log(log(MORPHO, [T["Repay"], MID, topic_addr(ALICE), topic_addr(ALICE)], word(1) + word(sh), block=109))
    assert b.stats["drift"] == 0 and b.stats["late_log"] == 1 and b.pos[(MID, ALICE)].shares == 0
    await b.refresh(b.verify_batch(0), 111)
    assert (MID, ALICE) not in b.pos
