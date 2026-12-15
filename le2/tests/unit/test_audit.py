"""Аудитор раундов: раунд → цели модели → ликвидация на цепи → строка «кто, где в блоке, почём, что видели мы»."""
from audit import store as S
from audit.round_auditor import T_TRANSFER, RoundAuditor, gain_usd, transfers_net
from oracle import aggregators as A
from protocols.moonwell.book import MoonwellBook
from protocols.moonwell.math import MarketState
from protocols.morpho import book as B
from tests.unit import test_morpho_book as MB
from tests.unit.fakes import clock_now, log, topic_addr, word

AGG, ATLAS, BOT, EOA, OWNER, POOL = ("0x" + x * 20 for x in ("a9", "58", "b0", "e0", "07", "9d"))
MID, ALICE, BOB, PROXY, MORPHO = MB.MID, MB.ALICE, MB.BOB, MB.PROXY, MB.MORPHO
TX1, TX2 = "0x" + "11" * 32, "0x" + "22" * 32


def transfer(token, frm, to, amt):
    return log(token, [T_TRANSFER, topic_addr(frm), topic_addr(to)], word(amt))


def test_transfers_net_and_gain():
    logs = [transfer(MB.COLL, MORPHO, BOT, 10 ** 8), transfer(MB.COLL, BOT, POOL, 10 ** 8),
            transfer(MB.LOAN, POOL, BOT, 52_000 * 10 ** 6), transfer(MB.LOAN, BOT, MORPHO, 50_000 * 10 ** 6),
            transfer(MB.LOAN, BOT, OWNER, 2_000 * 10 ** 6)]
    net = transfers_net(logs)
    assert net[BOT] == {MB.COLL: 0, MB.LOAN: 0} and net[OWNER] == {MB.LOAN: 2_000 * 10 ** 6}
    usd = {MB.LOAN: 1e-6}.get
    # Morpho получил погашение, но отдал залог (расход) — не выгодоприобретатель; пул — тоже; остаётся владелец бота
    assert gain_usd(net, {MORPHO}, usd) == 2000.0
    assert gain_usd(net, {MORPHO, OWNER}, usd) == 0.0 and gain_usd(net, set(), lambda t: None) is None


async def setup(tmp_path, pos):
    c, morpho = await MB.make(pos)
    feeds = A.Feeds(c, c.MC)
    f = A.Feed(proxy=PROXY, agg=AGG, kind="dual", desc="BTC / USD", answer=60_000 * 10 ** 8, layout_ok=True)
    feeds.by_proxy[PROXY], feeds.by_agg[AGG] = f, [f]
    mw = MoonwellBook(c, c.MC, "0x" + "c1" * 20, "0x" + "c2" * 20)
    mw.markets["0x" + "d1" * 20] = MarketState(m="0x" + "d1" * 20, underlying=MB.LOAN, decimals=6, price=10 ** 30)
    journal = []
    store = S.Store(tmp_path / "audit.sqlite")
    aud = RoundAuditor(read=c, store=store, feeds=feeds, morpho=morpho, moonwell=mw, clock=clock_now(), atlas=ATLAS,
                       window_blocks=300, journal=lambda k, **kw: journal.append((k, kw)))
    aud.reprice()
    return c, morpho, feeds, aud, store, journal


def liq_log(borrower, repaid_usd, seized, block, tx, tx_idx, log_idx=5):
    return log(MORPHO, [MB.T["Liquidate"], MID, topic_addr(BOT), topic_addr(borrower)],
               word(repaid_usd * 10 ** 6) + word(MB.shares_for(repaid_usd)) + word(seized) + word(0) + word(0),
               block=block, tx=tx, tx_idx=tx_idx, log_idx=log_idx)


async def test_round_then_backrun_liquidation(tmp_path):
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8),
                                                                    BOB: (MB.shares_for(30_000), 10 ** 8)})
    assert abs(aud.usd(MB.LOAN) - 1e-6) < 1e-18 and abs(aud.usd(MB.COLL) - 60_000 / 1e8) < 1e-9   # залог — через оракул
    # раунд: BTC 58k → Alice ликвидируема по модели; разлок Atlas через 12 блоков; бэкран в блоке разлока на idx 3
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(58_000 * 10 ** 8), word(700)], word(1), block=1000, tx_idx=1)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1012, tx=TX2, tx_idx=2)))
    aud.on_head(1012, 10 ** 7)
    seized = 9 * 10 ** 7
    lg = liq_log(ALICE, 50_000, seized, 1012, TX1, 3)
    c.receipts[TX1] = {"gasUsed": hex(300_000), "effectiveGasPrice": hex(10 ** 7 + 500 * 10 ** 9), "l1Fee": hex(10 ** 12),
                       "logs": [lg, transfer(MB.COLL, MORPHO, BOT, seized), transfer(MB.COLL, BOT, POOL, seized),
                                transfer(MB.LOAN, POOL, BOT, 51_500 * 10 ** 6), transfer(MB.LOAN, BOT, MORPHO, 50_000 * 10 ** 6),
                                transfer(MB.LOAN, BOT, OWNER, 1_500 * 10 ** 6)]}
    c.txs[TX1] = {"from": EOA, "to": BOT}
    pre = aud.morpho_pre(lg)                                      # ДО того, как книга применит лог
    aud.on_liq("morpho", morpho.apply_log(lg), pre)
    await aud.drain()
    (r,) = await store.query("SELECT * FROM liqs")
    assert (r["pair"], r["borrower"], r["contract"], r["sender"], r["atlas"]) == ("cbBTC/USDC", ALICE, BOT, EOA, 0)
    assert (r["round_id"], r["d_blocks"], r["same_tx"], r["tx_idx"]) == (700, 0, 0, 3)     # блок разлока, за metacall
    assert (r["in_book"], r["in_targets"]) == (1, 1) and r["hf_model"] > 1                # до раунда была здорова
    assert (r["klass"], r["d_unlock"], r["taker"]) == ("b0", 0, "rival")                  # за metacall в его блоке
    assert r["tip_gwei"] == 500.0 and r["gas_used"] == 300_000 and abs(r["gas_eth"] - 0.15000400) < 1e-6
    assert r["repaid_usd"] == 50_000.0 and r["bonus_usd"] == 2_200.0                       # 0.9 BTC × 58k − 50k
    assert r["gain_usd"] == 1_500.0                                                        # факт меньше премии: DEX
    (rd,) = await store.query("SELECT * FROM rounds")
    assert (rd["feed"], rd["block"], rd["unlock_block"], rd["unlock_tx"], rd["n_targets"]) == ("BTC / USD", 1000, 1012, TX2, 1)
    assert rd["prize_usd"] > 2000 and aud.stats["missed_book"] == 0
    text = await S.report(store, 0)
    assert "BTC / USD R700" in text and "разлок +12" in text and "tip 500 gwei" in text and "совпало 1" in text
    assert (await S.coverage(store, 0))["morpho"] == {"n": 1, "in_book": 1, "in_targets": 1, "atlas": 0, "bonus_usd": 2200.0}
    await store.close()


async def test_missed_borrower_atlas_tx_and_batch_split(tmp_path):
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(58_000 * 10 ** 8), word(700)], word(1), block=1000)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1005, tx=TX1, tx_idx=1)))
    stranger = "0x" + "5a" * 20
    l1, l2 = liq_log(ALICE, 50_000, 9 * 10 ** 7, 1005, TX1, 1, 5), liq_log(stranger, 10_000, 2 * 10 ** 7, 1005, TX1, 1, 6)
    c.receipts[TX1] = {"gasUsed": hex(900_000), "effectiveGasPrice": hex(2 * 10 ** 9), "logs": [
        l1, l2, transfer(MB.LOAN, POOL, OWNER, 3_000 * 10 ** 6)]}
    c.txs[TX1] = {"from": EOA, "to": ATLAS}
    c.blocks[1005] = {"baseFeePerGas": hex(10 ** 9)}              # голову блока не видели — base fee с цепи
    for lg in (l1, l2):
        pre = aud.morpho_pre(lg)
        aud.on_liq("morpho", morpho.apply_log(lg), pre)
    await aud.drain()
    a, s = await store.query("SELECT * FROM liqs ORDER BY log_idx")
    assert a["atlas"] == s["atlas"] == 1 and a["same_tx"] == 1 and a["tip_gwei"] == 1.0
    assert (a["klass"], a["taker"]) == ("b0", "atlas")                                   # в самой tx metacall
    assert a["gain_usd"] == s["gain_usd"] == 1_500.0              # выгода tx делится на её ликвидации
    assert (s["in_book"], s["in_targets"]) == (0, 0) and aud.stats["missed_book"] == 1
    assert [k for k, _ in journal if k == "audit_missed"] == ["audit_missed"]              # тревога: цели не было в книге
    assert (await S.coverage(store, 0))["morpho"]["in_book"] == 1
    await store.close()


async def test_liquidation_without_round_and_lagging_node(tmp_path, monkeypatch):
    import asyncio
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})

    async def nosleep(_s):
        return None
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    lg = liq_log(ALICE, 50_000, 9 * 10 ** 7, 5000, TX1, 0)        # раунда в окне нет; квитанции у узла нет
    aud.on_liq("morpho", morpho.apply_log(lg), {"in_book": True, "hf": 0.99})
    await aud.drain()
    (r,) = await store.query("SELECT * FROM liqs")
    assert r["round_id"] is None and r["contract"] is None and r["bonus_usd"] is not None
    assert aud.stats["no_round"] == 1 and aud.stats["rpc_fail"] == 1                       # сбой узла — не вердикт
    await store.close()


async def test_trigger_prefers_unlocked_round_over_fresher_locked(tmp_path):
    """Ревью: у Dual цена применяется разлоком — ликвидацию вызвал разлоченный раунд, а не более свежий transmit."""
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(58_000 * 10 ** 8), word(700)], word(1), block=1000)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(57_900 * 10 ** 8), word(701)], word(1), block=1008)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1010)))
    assert aud._trigger([PROXY], 1010).round_id == 700 and aud._trigger([PROXY], 1009).round_id == 701
    assert aud._trigger([PROXY], 999) is None and aud._trigger([PROXY], 1010 + 301) is None
    await store.close()


async def test_moonwell_off_skips_moonwell_targets(tmp_path):
    """Флаг moonwell_off: цели раунда Moonwell не считаются, цены Moonwell для USD остаются (G16)."""
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.mw_targets = False
    aud.moonwell.pending_prices = lambda *a: (_ for _ in ()).throw(AssertionError("Moonwell при флаге"))
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(58_000 * 10 ** 8), word(700)], word(1), block=1000, tx_idx=1)))
    rec = aud.rounds[(AGG, 700)]
    assert rec.targets and all(k[0] == "morpho" for k in rec.targets) and aud.usd(MB.LOAN)
    await store.close()


async def test_classes_by_metacall_of_same_collateral(tmp_path):
    """G6: класс по последнему metacall (разлоку Dual) залога с учётом места в блоке; кто взял — atlas / we / rival."""
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(58_000 * 10 ** 8), word(700)], word(1), block=995)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1000, tx=TX2, tx_idx=5)))
    k = aud.klass
    assert k([PROXY], 1000, 6) == ("b0", 0) and k([PROXY], 1000, 4) == ("cutoff", None)   # до metacall в его блоке
    assert k([PROXY], 1003, 0) == ("tail", 3) and k([PROXY], 1010, 0) == ("tail", 10)
    assert k([PROXY], 1011, 0) == ("dust", 11) and k([PROXY], 1150, 0) == ("dust", 150)
    assert k([PROXY], 1151, 0) == ("cutoff", 151)                                          # metacall далеко — cutoff
    assert k([], 1003, 0) == ("unknown", None)                                             # фиды залога не раскрыты
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(57_000 * 10 ** 8), word(701)], word(1), block=1001)))
    assert k([PROXY], 1150, 0) == ("dust", 150) and k([PROXY], 1152, 0) == ("cutoff", 152)  # R+1 без разлока: cutoff
    feeds.by_proxy[PROXY].kind = "ocr2"
    assert k([PROXY], 1003, 0) == ("no_atlas", None)                                       # у залога нет Dual
    feeds.by_proxy[PROXY].kind = "dual"
    aud.ours = {EOA}
    lg = liq_log(ALICE, 50_000, 9 * 10 ** 7, 1004, TX1, 0)
    c.receipts[TX1] = {"gasUsed": hex(300_000), "effectiveGasPrice": hex(10 ** 7 + 180 * 10 ** 9), "logs": [lg]}
    c.txs[TX1] = {"from": EOA, "to": BOT}
    aud.on_head(1004, 10 ** 7)
    aud.on_liq("morpho", morpho.apply_log(lg), aud.morpho_pre(lg))
    await aud.drain()
    (r,) = await store.query("SELECT * FROM liqs")
    assert (r["klass"], r["d_unlock"], r["taker"]) == ("tail", 4, "we") and aud.summary()["klass"] == {"tail": 1}
    rows = await S.by_class(store, 0)
    assert rows == [{"klass": "tail", "taker": "we", "n": 1, "bonus_usd": 2200.0, "gain_usd": None}]
    assert "tail: we 1" in await S.report(store, 0)
    await store.close()


async def test_store_adds_class_columns_to_old_db(tmp_path):
    """База аудита на сервере создана до разметки классов — колонки дописываются при открытии, данные целы."""
    import sqlite3
    path = tmp_path / "audit.sqlite"
    old = S.SCHEMA.replace("klass TEXT, d_unlock INTEGER,\n  taker TEXT, ", "")
    assert "klass" not in old
    db = sqlite3.connect(path)
    db.executescript(old)
    db.execute("INSERT INTO liqs (tx, log_idx, block) VALUES ('0xold', 1, 7)")
    db.commit()
    db.close()
    store = S.Store(path)
    await store.put_liq({"tx": "0xnew", "log_idx": 2, "block": 8, "klass": "b0", "d_unlock": 0, "taker": "atlas"})
    rows = await store.query("SELECT tx, klass, taker FROM liqs ORDER BY block")
    assert rows == [{"tx": "0xold", "klass": None, "taker": None}, {"tx": "0xnew", "klass": "b0", "taker": "atlas"}]
    await store.close()


def swap_log(pool, block=1005, tx=TX1):
    from audit.round_auditor import SWAPS
    return log(pool, [sorted(SWAPS)[0]], word(0), block=block, tx=tx)


def test_metacall_sale_by_pools():
    from audit.round_auditor import metacall_sale
    P2, SOLVER = "0x" + "9e" * 20, "0x" + "5e" * 20
    seized = 9 * 10 ** 7
    logs = [liq_log(ALICE, 50_000, seized, 1005, TX1, 1, 5), liq_log(BOB, 10_000, 10 ** 7, 1005, TX1, 1, 6),
            transfer(MB.COLL, MORPHO, SOLVER, seized + 10 ** 7),
            transfer(MB.COLL, SOLVER, POOL, 2 * 10 ** 7), swap_log(POOL),            # продажа в пул V3
            transfer(MB.COLL, SOLVER, P2, 10 ** 7), swap_log(P2),                    # и во второй
            transfer(MB.COLL, SOLVER, OWNER, 5 * 10 ** 7)]                           # остаток — себе, не продажа
    got = metacall_sale(logs, MORPHO, {MID: MB.COLL}.get)
    assert got == {MB.COLL: {"seized": 10 ** 8, "sold": 3 * 10 ** 7, "pools": {POOL: 2 * 10 ** 7, P2: 10 ** 7}}}
    assert metacall_sale(logs, MORPHO, lambda mid: None) == {}                       # рынок не в книге — не считаем
    assert metacall_sale(logs[2:], MORPHO, {MID: MB.COLL}.get) == {}                 # без Liquidate Morpho


async def test_metacall_sale_row_once_per_tx_and_summary(tmp_path):
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8),
                                                                    BOB: (MB.shares_for(30_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(50_000 * 10 ** 8), word(700)], word(1), block=1000)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1005, tx=TX1, tx_idx=1)))
    l1, l2 = liq_log(ALICE, 50_000, 6 * 10 ** 7, 1005, TX1, 1, 5), liq_log(BOB, 30_000, 4 * 10 ** 7, 1005, TX1, 1, 6)
    c.receipts[TX1] = {"gasUsed": hex(900_000), "effectiveGasPrice": hex(2 * 10 ** 9), "logs": [
        l1, l2, transfer(MB.COLL, MORPHO, ATLAS, 10 ** 8), transfer(MB.COLL, ATLAS, POOL, 2 * 10 ** 7), swap_log(POOL)]}
    c.txs[TX1] = {"from": EOA, "to": ATLAS}
    c.blocks[1005] = {"baseFeePerGas": hex(10 ** 9)}
    for lg in (l1, l2):
        pre = aud.morpho_pre(lg)
        aud.on_liq("morpho", morpho.apply_log(lg), pre)
    await aud.drain()
    (r,) = await store.query("SELECT * FROM sales")                                  # одна строка на (tx, залог)
    assert (r["tx"], r["coll"], r["sym"], r["seized"], r["sold"], r["frac"]) == (TX1, MB.COLL, "cbBTC", str(10 ** 8),
                                                                                str(2 * 10 ** 7), 0.2)
    assert abs(r["seized_usd"] - 60_000) < 1 and aud.summary()["consume"] == {"cbBTC": 0.2}
    (cs,) = await S.consume_by_coll(store, 0)
    assert (cs["sym"], cs["n"], cs["none"]) == ("cbBTC", 1, 0) and cs["sold_usd"] == 12_000
    assert "consume): cbBTC 20%" in await S.report(store, 0)
    await store.close()


async def test_unlocks_snapshot_roundtrip(tmp_path):
    _c, _m, feeds, aud, store, _j = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1005, tx=TX1, tx_idx=1)))
    d = aud.dump()
    _c2, _m2, feeds2, aud2, store2, _j2 = await setup(tmp_path / "b", {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    assert aud2.klass([PROXY], 1100, 0)[0] == "cutoff"                             # после рестарта без снимка — ложный
    aud2.on_round(feeds2.on_log(log(AGG, [A.T_SECONDARY, word(701)], block=1050, tx=TX2, tx_idx=2)))   # дочитка
    assert aud2.load(d) == 2 and aud2.unlocks[AGG] == [(1005, 1), (1050, 2)]
    assert aud2.load(d) == 2                                                         # повторная загрузка не двоит
    assert aud2.klass([PROXY], 1100, 0) == ("dust", 50) and aud2.klass([PROXY], 1006, 0) == ("tail", 1)
    await store.close()
    await store2.close()


async def test_sale_failure_does_not_drop_liq_row(tmp_path):
    c, morpho, feeds, aud, store, journal = await setup(tmp_path, {ALICE: (MB.shares_for(50_000), 10 ** 8)})
    aud.on_round(feeds.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(50_000 * 10 ** 8), word(700)], word(1), block=1000)))
    aud.on_round(feeds.on_log(log(AGG, [A.T_SECONDARY, word(700)], block=1005, tx=TX1, tx_idx=1)))
    l1 = liq_log(ALICE, 50_000, 6 * 10 ** 7, 1005, TX1, 1, 5)
    c.receipts[TX1] = {"gasUsed": hex(1), "effectiveGasPrice": hex(1), "logs": [l1]}
    c.txs[TX1] = {"from": EOA, "to": ATLAS}
    c.blocks[1005] = {"baseFeePerGas": hex(1)}

    async def boom(_row):
        raise RuntimeError("диск")
    store.put_sale = boom
    pre = aud.morpho_pre(l1)
    aud.on_liq("morpho", morpho.apply_log(l1), pre)
    await aud.drain()
    assert len(await store.query("SELECT * FROM liqs")) == 1                   # строка ликвидации записана
    assert TX1 not in aud.sales_seen and any(k == "audit_error" for k, _ in journal)
    await store.close()
