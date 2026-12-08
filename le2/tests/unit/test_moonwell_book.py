"""Книга Moonwell: рынки и фиды с цепи, двухфазное чтение позиций, события, цели раунда, страж."""
from eth_abi import encode
from eth_utils import keccak

from protocols.moonwell import book as B
from tests.unit.fakes import FakeChain, addr_word, log, topic_addr, word

COMP, ORACLE = "0x" + "c0" * 20, "0x" + "0c" * 20
M_ETH, M_USD, U_ETH, U_USD = ("0x" + x * 20 for x in ("e1", "d1", "e0", "d0"))
WRAP, PROXY, COMPOSITE = ("0x" + x * 20 for x in ("f0", "f1", "f2"))
ALICE, BOB, LIQ = ("0x" + x * 20 for x in ("0a", "0b", "99"))
EXP = 10 ** 18
T = {n: t for t, n in B.EV.items()}


def chain(eth_answer=2000 * 10 ** 8, snaps=None):
    c = FakeChain()
    snaps = snaps or {}
    c.view(COMP, B.S_ALL_MARKETS, encode(["address[]"], [[M_ETH, M_USD]]))
    for s, v in zip(B.S_GLOBAL, (5 * 10 ** 17, 11 * 10 ** 17, 0)):
        c.view(COMP, s, word(v))
    c.view(COMP, B.S_MARKETS, word(1) + word(8 * 10 ** 17))
    c.view(COMP, B.S_ASSETS_IN, lambda a, s: encode(["address[]"], [[M_ETH, M_USD] if "0x" + a[12:].hex() in snaps else []]))
    c.view(c.MC, B.S_MC_TS, word(1_800_000_000))
    for m, u, sym, dec in ((M_ETH, U_ETH, "WETH", 18), (M_USD, U_USD, "USDC", 6)):
        c.view(m, B.S_UNDERLYING, addr_word(u))
        c.view(m, B.S_PSS, word(3 * 10 ** 16))
        c.view(u, B.S_SYMBOL, encode(["string"], [sym]))
        c.view(u, B.S_DECIMALS, word(dec))
        for s, v in zip(B.S_PER, (2 * 10 ** 26 if m == M_ETH else 2 * 10 ** 14, EXP, 1000, 0, 10 ** 12, 0, 0, 10 ** 21, 10 ** 16)):
            c.view(m, s, word(v))
        c.view(m, B.S_SNAPSHOT, lambda a, s, m=m: word(0) + word(snaps.get("0x" + a[12:].hex(), {}).get(m, (0, 0))[0])
               + word(snaps.get("0x" + a[12:].hex(), {}).get(m, (0, 0))[1]) + word(0))
    c.view(ORACLE, B.S_GET_FEED, lambda a, s: addr_word(WRAP if b"WETH" in a else COMPOSITE))
    c.view(ORACLE, B.S_PRICE, lambda a, s: word(2000 * EXP if "0x" + a[12:].hex() == M_ETH else 10 ** 30))
    c.view(WRAP, B.S_PRICE_FEED, addr_word(PROXY))
    c.view(WRAP, B.S_DECIMALS, word(8))
    c.view(WRAP, B.S_DELAY, word(10))
    c.view(WRAP, B.S_LATEST, word(1) + word(eth_answer) + word(0) + word(0) + word(1))
    return c


async def make(snaps, **kw):
    c = chain(snaps=snaps, **kw)
    b = B.MoonwellBook(c, c.MC, COMP, ORACLE)
    assert await b.load_markets(100) == 2 and await b.load_markets(100) == 0
    await b.tick(100)
    b.add(snaps)
    await b.refresh(b.verify_batch(0), 100)
    return c, b


async def test_markets_feeds_and_self_check():
    c, b = await make({})
    assert b.markets[M_ETH].symbol == "WETH" and b.markets[M_USD].decimals == 6 and b.ts == 1_800_000_000
    assert (b.close_factor, b.liquidation_incentive, b.seize_paused) == (5 * 10 ** 17, 11 * 10 ** 17, False)
    assert b.feeds[M_ETH].proxy == PROXY and b.feeds[M_USD].proxy == "" and b.feed_proxies() == {PROXY}
    assert b.feeds[M_ETH].self_check and b.markets[M_ETH].cf == 8 * 10 ** 17
    assert b.pending_prices(PROXY, 1800 * 10 ** 8) == {M_ETH: 1800 * EXP}
    assert set(b.log_addresses()) == {M_ETH, M_USD, COMP}
    _c, b2 = await make({}, eth_answer=1999 * 10 ** 8)            # фид ≠ цене оракула: ручная цена → не считаем
    assert not b2.feeds[M_ETH].self_check and b2.pending_prices(PROXY, 1) == {}


async def test_refresh_round_targets_and_dust():
    # Alice: 20 ETH залога ($40k, CF 0.8 → $32k) под $30k долга; Bob — пыль $5
    snaps = {ALICE: {M_ETH: (10 ** 11, 0), M_USD: (0, 30_000 * 10 ** 6)}, BOB: {M_ETH: (10 ** 9, 0), M_USD: (0, 5 * 10 ** 6)}}
    c, b = await make(snaps)
    assert set(b.accounts) == {ALICE} and BOB in b.dead and not b.dirty
    assert abs(b.hf(ALICE) - 32 / 30) < 1e-9 and b.debt_usd(ALICE) == 30_000
    assert b.round_targets({M_ETH: 1900 * EXP}) == []              # $30.4k ≥ $30k
    t = b.round_targets(b.pending_prices(PROXY, 1800 * 10 ** 8))   # $28.8k < $30k
    assert [(x["borrower"], x["m_loan"], x["m_coll"]) for x in t] == [(ALICE, M_USD, M_ETH)]
    assert t[0]["shortfall"] == 1_200 * EXP and t[0]["hf"] < 1


async def test_events_wake_and_liquidation_event():
    snaps = {ALICE: {M_ETH: (10 ** 11, 0), M_USD: (0, 30_000 * 10 ** 6)}, BOB: {M_ETH: (10 ** 9, 0), M_USD: (0, 5 * 10 ** 6)}}
    c, b = await make(snaps)
    assert b.apply_log(log(M_ETH, [T["Redeem"]], addr_word(BOB) + word(1) + word(1)))["ev"] == "Redeem"
    assert BOB in b.dead and BOB not in b.dirty                   # Redeem мёртвого не будит
    b.apply_log(log(M_ETH, [T["Transfer"], topic_addr(LIQ), topic_addr(BOB)], word(5)))
    assert BOB in b.accounts and BOB in b.dirty and BOB not in b.dead
    new = "0x" + "7a" * 20
    b.apply_log(log(M_USD, [T["Borrow"]], addr_word(new) + word(1) * 3))
    assert new in b.accounts and new in b.dirty                   # новый заёмщик — сразу в книге
    ev = b.apply_log(log(M_USD, [T["LiquidateBorrow"]], addr_word(LIQ) + addr_word(ALICE) + word(15_000 * 10 ** 6)
                         + addr_word(M_ETH) + word(4 * 10 ** 10), block=777, tx_idx=2, log_idx=9))
    assert (ev["borrower"], ev["liquidator"], ev["m_loan"], ev["m_coll"]) == (ALICE, LIQ, M_USD, M_ETH)
    assert (ev["repaid"], ev["seized"], ev["block"], ev["tx_idx"], ev["log_idx"]) == (15_000 * 10 ** 6, 4 * 10 ** 10, 777, 2, 9)
    assert ALICE in b.dirty and b.apply_log(log(U_ETH, [T["Transfer"], topic_addr(LIQ), topic_addr(BOB)], word(5))) is None


async def test_snapshot_roundtrip_and_guard():
    c, b = await make({ALICE: {M_ETH: (10 ** 11, 0), M_USD: (0, 30_000 * 10 ** 6)}})
    b.dead.add(BOB)
    d = b.dump()
    b2 = B.MoonwellBook(c, c.MC, COMP, ORACLE)
    assert b2.load(d) == 100 and set(b2.accounts) == {ALICE} and b2.dead == {BOB} and b2.dirty == {ALICE}
    p = B.guard_predicate(M_USD, ALICE, 123)["params"]
    want = keccak(bytes(12) + bytes.fromhex(ALICE[2:]) + (16).to_bytes(32, "big"))
    assert p["slot"] == "0x" + want.hex() and p["op"] == "=" and int(p["value"], 16) == 123
    assert B.oracle_price(2000 * 10 ** 8, 8, 18) == 2000 * EXP and B.oracle_price(10 ** 8, 8, 6) == 10 ** 30
