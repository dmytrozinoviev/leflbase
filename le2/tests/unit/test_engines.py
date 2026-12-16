"""Разрезка main.py (3а п.1, 16.12): наблюдатель и движок Morpho на одном ядре; книга движка — рынки с Dual;
пауза общая для процессов (data/STOP, data/PAUSE)."""
import fcntl
import os
import time

import pytest

from engines.morpho import MorphoEngine
from engines.observer import Observer
from ops import config as cfgmod
from ops.control import Control
from oracle.aggregators import T_ANSWER_UPDATED, Feed
from protocols.morpho import book as B
from protocols.morpho import census
from tests.unit import test_morpho_book as MB
from tests.unit.fakes import log, word

AGG_D, AGG_O, PX_D, PX_O = "0x" + "d1" * 20, "0x" + "e1" * 20, "0x" + "d2" * 20, "0x" + "e2" * 20


def cfg_at(tmp_path):
    cfg = cfgmod.load("base", "/nonexistent").model_copy(update={"root": tmp_path})
    (tmp_path / "networks" / "base").mkdir(parents=True, exist_ok=True)
    (tmp_path / "networks" / "base" / "pools.json").write_text("[]")
    return cfg


def market(mid, *feeds):
    m = B.Market(mid, MB.LOAN, MB.COLL, MB.ORACLE, MB.IRM, MB.LLTV, tba=MB.TBA, tbs=MB.TBS, price=MB.PRICE)
    m.feeds = tuple((px, 1) for px in feeds)
    return m


async def test_engine_keeps_only_dual_markets_and_ignores_the_rest(tmp_path):
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        assert eng.data == tmp_path / "data" / "morpho" and not hasattr(eng, "auditor")
        dual = Feed(proxy=PX_D, agg=AGG_D, kind="dual", layout_ok=True)
        ocr2 = Feed(proxy=PX_O, agg=AGG_O, kind="ocr2", layout_ok=True)
        unk = Feed(proxy="0x" + "f9" * 20, agg="0x" + "f8" * 20, kind="other", layout_ok=None)   # классификация не прошла
        for f in (dual, ocr2, unk):
            eng.feeds.by_proxy[f.proxy] = f
            eng.feeds.by_agg[f.agg] = [f]
        b = eng.morpho
        m_d, m_o, m_u, m_n = ("0x" + c * 64 for c in "1234")
        for mid, fs in ((m_d, (PX_O, PX_D)), (m_o, (PX_O,)), (m_u, (unk.proxy,)), (m_n, ())):
            b.markets[mid] = market(mid, *fs)
            b.by_market[mid] = {MB.ALICE}
            b.pos[(mid, MB.ALICE)] = B.Pos(5, 7, 1)
            for px in fs:
                b.by_proxy.setdefault(px, set()).add(mid)
        await eng._x_after_resolve()
        assert set(b.markets) == {m_d, m_u} and set(b.excluded) == {m_o, m_n}
        assert (m_o, MB.ALICE) not in b.pos and b.by_proxy[PX_O] == {m_d}
        assert eng._aggregators() == sorted({AGG_D, AGG_O, unk.agg})      # фиды рынков книги, а не все из реестра
        assert b.add([(m_o, MB.BOB)]) == 0 and (m_o, MB.BOB) not in b.pos       # census мимо отсечённого
        t = MB.T["Borrow"]
        who = "0x" + "00" * 12 + MB.BOB[2:]
        assert b.apply_log(log(b.morpho, [t, m_o, who, who], word(0) + word(1) + word(1), block=9)) is None
        assert m_o not in b.new_markets
        seen = []
        eng.lane.on_round = lambda agg, rid, ans: seen.append((agg, rid, ans))
        eng._on_log(log(AGG_D, [T_ANSWER_UPDATED, hex(123), hex(77)], word(0), block=10))
        assert seen == [(AGG_D, 77, 123)] and dual.round == 77
    finally:
        await eng.close()


async def test_observer_has_no_execution_and_pause_is_shared(tmp_path):
    cfg = cfg_at(tmp_path)
    obs = Observer(cfg)
    try:
        assert not hasattr(obs, "lane") and not hasattr(obs, "fleet") and not hasattr(obs, "pools")
        other = Control(cfg.data_dir / "STOP")                          # «движок» в другом процессе
        assert other.paused() == ""
        obs.commands()["pause"][1]("5")
        assert other.paused() == "пауза из TG"
        obs.commands()["resume"][1]("")
        assert other.paused() == ""
        (cfg.data_dir / "STOP").write_text("")
        assert other.paused() == "файл data/STOP"
    finally:
        await obs.close()


def test_pause_file_unreadable_is_stricter(tmp_path, monkeypatch):
    c = Control(tmp_path / "STOP")
    (tmp_path / "PAUSE").write_text("мусор")
    assert c.paused() == "файл data/PAUSE не читается"
    t = time.time()
    monkeypatch.setattr(time, "time", lambda: t + 7200)            # битый файл держит паузу дольше часа
    assert c.paused() == "файл data/PAUSE не читается"
    c.resume()
    assert c.paused() == ""


async def test_engine_readmits_market_when_feed_turns_dual_and_runs_census(tmp_path, monkeypatch):
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        f = Feed(proxy=PX_O, agg=AGG_O, kind="ocr2", layout_ok=True)
        eng.feeds.by_proxy[PX_O] = f
        b, mid = eng.morpho, "0x" + "5" * 64
        b.markets[mid] = market(mid, PX_O)
        b.by_market[mid] = {MB.ALICE}
        b.pos[(mid, MB.ALICE)] = B.Pos(5, 7, 1)
        b.by_proxy[PX_O] = {mid}
        await eng._x_after_resolve()
        assert mid in b.excluded and not b.markets
        calls = []

        async def fetch(chain_id):
            calls.append(chain_id)
            return [(mid, MB.ALICE)]
        monkeypatch.setattr(census, "fetch", fetch)
        f.kind = "dual"                                             # Chainlink перевёл фид на SVR
        await eng._x_after_resolve()
        assert mid in b.markets and not b.excluded and b.by_proxy[PX_O] == {mid}
        assert calls and (mid, MB.ALICE) in b.pos
        f.agg, f.kind = "", "other"                                 # пустой aggregator() в одной пачке
        await eng._x_after_resolve()
        assert mid in b.markets                                     # бывший Dual — рынок держим
    finally:
        await eng.close()


def test_engine_refuses_wallets_held_by_another_process(tmp_path):
    from eth_account import Account
    key = "0x" + "11" * 32
    cfg = cfg_at(tmp_path)
    cfg = cfg.model_copy(update={"keys": {n: key for n in list(cfg.fleet.wallets)[:1]}})
    eng = MorphoEngine(cfg)
    other = cfg.data_dir / "moonwell"
    other.mkdir(parents=True)
    (other / "WALLETS").write_text(Account.from_key(key).address.lower())
    fd = os.open(other / "LOCK", os.O_RDWR | os.O_CREAT)                  # другой процесс жив
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(SystemExit, match="заняты процессом moonwell"):
            eng.claim_wallets()
        (other / "WALLETS").write_text("0x" + "ab" * 20)
        eng.claim_wallets()
        assert (eng.data / "WALLETS").read_text() == Account.from_key(key).address.lower()
    finally:
        os.close(fd)
        os.close(eng._lock)


async def test_observer_holds_no_keys_but_knows_our_addresses(tmp_path):
    from eth_account import Account
    key = "0x" + "22" * 32
    cfg = cfg_at(tmp_path)
    cfg = cfg.model_copy(update={"keys": {n: key for n in list(cfg.fleet.wallets)[:1]}})
    obs = Observer(cfg)
    try:
        assert obs.cfg.keys == {} and Account.from_key(key).address.lower() in obs.auditor.ours
        assert not hasattr(obs, "hot")
    finally:
        await obs.close()


async def test_snapshot_gap_runs_census_at_once(tmp_path, monkeypatch):
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        seen = []

        async def fetch(chain_id):
            seen.append(chain_id)
            return []
        monkeypatch.setattr(census, "fetch", fetch)
        assert await eng.census("book_gap") == 0 and seen
    finally:
        await eng.close()


async def test_second_instance_of_engine_process_refuses_and_stale_wallets_dont_block(tmp_path):
    from eth_account import Account
    key = "0x" + "33" * 32
    cfg = cfg_at(tmp_path)
    cfg = cfg.model_copy(update={"keys": {n: key for n in list(cfg.fleet.wallets)[:1]}})
    a, b = MorphoEngine(cfg), MorphoEngine(cfg)          # le2-morpho и vt_probe на том же data/morpho
    try:
        a.claim_wallets()
        with pytest.raises(SystemExit, match="уже запущен"):
            b.claim_wallets()
        await a.close()                                   # процесс вышел — LOCK свободен
        stale = cfg.data_dir / "moonwell"                 # WALLETS остановленного процесса с теми же адресами
        stale.mkdir()
        (stale / "WALLETS").write_text(Account.from_key(key).address.lower())
        b.claim_wallets()
    finally:
        await a.close()
        await b.close()


async def test_engine_tracks_route_pools_and_feeds_them_from_logs(tmp_path):
    from chain.feed import Head
    from dex.pools import PoolState
    from tests.unit import test_pools_live as PL
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        b = eng.morpho
        m = market("0x" + "7" * 64, PX_D)
        m.coll, m.loan = PL.T0, PL.T1
        b.markets[m.id] = m
        weth = eng.cfg.dex.mids[0].lower()
        pairs = eng.route_pairs()
        assert (PL.T0, PL.T1) in pairs and (PL.T0, weth) in pairs and (weth, PL.T1) in pairs
        eng.pools.pools = {PL.POOL: PoolState(PL.POOL, "uniswap")}
        p = eng.pools.pools[PL.POOL]
        p.t0, p.t1 = PL.T0, PL.T1
        eng.pools.by_pair = {tuple(sorted((PL.T0, PL.T1))): [PL.POOL]}
        eng.feeds.by_proxy[PX_D] = Feed(proxy=PX_D, agg=AGG_D, kind="dual", layout_ok=True)
        await eng._x_after_resolve()
        assert eng.pools.tracked == {PL.POOL} and PL.POOL in eng._x_log_addresses()
        assert not eng._stream_ok()                                   # нет головы и курсора
        eng.feed.head, eng.feed._cursor = Head(n=100, hash="0x", ts=0, ms=0, base_fee=1, exact=False, src="t", t_recv=0.0), 90
        assert eng._stream_ok()
        eng.feed._cursor = 70
        assert not eng._stream_ok()                                   # дочитка отстала > live_lag_blocks
        p.blk = p.tblk = 50
        eng._on_log(PL.swap(1, -1, 2 ** 96, 10 ** 18, 7, 60))
        assert p.tick == 7 and eng.pools.stats["events"] == 1
        for cb in eng.feed._gap_cbs:                                  # дыра потока → все пулы перечитать
            cb(1, 2)
        assert p.dirty and p.tdirty and eng.pools.due() == [PL.POOL]
        assert eng._x_no_backfill() == {PL.POOL}
    finally:
        await eng.close()
