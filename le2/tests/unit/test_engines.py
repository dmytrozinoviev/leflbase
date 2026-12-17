"""Разрезка main.py (3а п.1, 16.12): наблюдатель и движок Morpho на одном ядре; книга движка — рынки с Dual;
пауза общая для процессов (data/STOP, data/PAUSE)."""
import asyncio
import dataclasses
import fcntl
import os
import time

import pytest

from engines.morpho import MorphoEngine
from exec.preflight import VOWNER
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


async def test_engine_m1_shadow_journals_plans_once_and_survives_errors(tmp_path):
    """Сессия 6 ч.1 (17.12): без кошельков роли m1 в shadow — план M1 только в журнал `m1_plan` (полосы и баланс тени),
    тот же раунд и класс второй раз не пишется; разлок → заранее; ошибка стратегии — `m1_error`, цикл жив; пауза — тишина;
    бой без Lite V3 — M1 молчит."""
    from chain.feed import Head
    from exec.vt_lane import Plan
    from oracle.aggregators import T_SECONDARY
    from exec.preflight import SimOut
    eng = MorphoEngine(cfg_at(tmp_path))
    sims = []

    class Pre:                                                       # симуляция (слой 1) — подставная, без сети
        stats: dict = {}

        async def check(self, preds, extra, data, frm, loan, oracle=""):
            sims.append((frm, loan))
            return SimOut(True, gas=500_000, gas_worst=500_000, gas_cur=450_000, profit=10 ** 18)
    eng.pre = Pre()
    try:
        assert eng.m1_virtual and "тень: планы в журнал" in eng._x_start_line()
        dual = Feed(proxy=PX_D, agg=AGG_D, kind="dual", layout_ok=True)
        eng.feeds.by_proxy[PX_D], eng.feeds.by_agg[AGG_D] = dual, [dual]
        eng.feed.head = Head(n=100, hash="0x", ts=1_797_500_000, ms=0, base_fee=10 ** 7, exact=False, src="t", t_recv=0.0)
        eng.gas.base_wei = 10 ** 7
        rec, calls = [], []
        eng.j = lambda k, **kw: rec.append((k, kw)) or {}
        meta = {"mode": "transmit", "klass": "b0", "market": "0x" + "7" * 64, "borrower": MB.ALICE, "agg": AGG_D,
                "round": 77, "block0": 100, "tip_gwei": 860.0, "edge_wei": 3 * 10 ** 16, "x": 0.05, "a_move": 0.01,
                "seized": 10 ** 8, "part": 0.5, "gas_exp": 400_000, "pools": [], "feed2": {}, "worst": {},
                "loan": MB.LOAN, "wpl": 1.0}
        pl = Plan(key="m1:x:" + MB.ALICE, role="m1", to="0x" + "00" * 20, data=b"", gas_limit=540_000, tip_wei=860,
                  preds=lambda ub: [], meta=meta, min_balance=int(0.5e18))  # не влезает в 0.15 — займёт крупную

        def on_transmit(r, env):
            calls.append(("t", r.round_id, env.free, env.balance_wei, env.head))
            return [pl]
        eng.m1.on_transmit = on_transmit
        eng.m1.advance = lambda agg, env: calls.append(("a", agg)) or []
        ans = log(AGG_D, [T_ANSWER_UPDATED, hex(123), hex(77)], word(0), block=100)
        eng._on_log(ans)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        eng._on_log(ans)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        c = eng.cfg.m1
        assert sims and sims[0][0] == VOWNER                                  # тень: симуляция от виртуального владельца
        assert any(k == "m1_sim" and kw["gas"] == 500_000 for k, kw in rec)
        assert next(kw for k, kw in rec if k == "m1_plan")["limit"] == 750_000   # слой 3: 500k × 1.5 > 540k
        assert calls[0] == ("t", 77, 3, int(1.4e18), 100)                     # полосы тени: 1.4, 1.4, 0.15
        env = eng.m1_env()                                                    # план занял крупную полосу (min_balance)
        assert (env.free, env.balance_wei, env.busy) == (2, int(1.4e18), {pl.key})
        plans = [kw for k, kw in rec if k == "m1_plan"]
        assert len(plans) == 1 and plans[0]["klass"] == "b0" and plans[0]["tip_gwei"] == 860.0
        assert eng.m1_vbusy[pl.key][1] in (0, 1)                             # виртуальная аренда: наименьшая ≥ 0.5 ETH
        small = dataclasses.replace(pl, key="m1:y:" + MB.ALICE, min_balance=int(0.1e18))
        eng._m1_journal(small, env)
        assert eng.m1_vbusy[small.key][1] == 2                                # мелкий план — в полосу 0.15, как lease
        huge = dataclasses.replace(pl, key="m1:z:" + MB.ALICE, min_balance=int(2e18))
        eng._m1_journal(huge, env)
        assert huge.key not in eng.m1_vbusy and rec[-1][0] == "m1_vskip"     # больше любой свободной — не встаёт
        del eng.m1_vbusy[small.key]
        assert any(k == "m1_eval" and kw["plans"] == 1 for k, kw in rec)
        eng.feed.head = Head(n=400, hash="0x", ts=1_797_500_080, ms=0, base_fee=10 ** 7, exact=False, src="t",
                             t_recv=0.0)                              # окно плана (100 + 150) прошло — полоса свободна
        assert eng.m1_env().free == 3 and not eng.m1_vbusy
        n0 = len(calls)
        eng._on_log(log(AGG_D, [T_ANSWER_UPDATED, hex(1), hex(70)], word(0), block=200))   # раунд старше головы на > 150
        assert len(calls) == n0
        eng._on_log(log(AGG_D, [T_SECONDARY, hex(77)], "0x", block=390))
        assert calls[-1] == ("a", AGG_D)
        eng.m1.on_transmit = lambda r, env: 1 / 0
        eng._on_log(log(AGG_D, [T_ANSWER_UPDATED, hex(124), hex(78)], word(0), block=302))
        assert rec[-1][0] == "m1_error" and "ZeroDivisionError" in rec[-1][1]["err"]
        n = len(calls)
        eng.control.paused = lambda: "STOP"
        eng._on_log(log(AGG_D, [T_ANSWER_UPDATED, hex(125), hex(79)], word(0), block=303))
        assert len(calls) == n
        eng.control.paused = lambda: ""
        eng.m1_virtual = False                                        # бой: кошельков m1 нет и Lite V3 не задан
        eng.m1.on_transmit = on_transmit
        eng._on_log(log(AGG_D, [T_ANSWER_UPDATED, hex(126), hex(80)], word(0), block=304))
        assert len(calls) == n
        assert "m1" in eng._x_heartbeat() and eng._x_heartbeat()["m1"]["virtual"] is False
    finally:
        await eng.close()


async def test_engine_m1_again_on_head_with_budget(tmp_path):
    """17.12: севшие цели (`again_q`) движок ставит снова на каждой голове (раньше очередь не забирал никто); расчёт —
    с потолком `[m1] budget_ms` (deadline в Env), обрезка — `cut` в `m1_eval`; пусто/пауза/бой без Lite — не зовёт."""
    from chain.feed import Head
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        eng.feed.head = Head(n=100, hash="0x", ts=1_797_500_000, ms=0, base_fee=10 ** 7, exact=False, src="t", t_recv=0.0)
        eng.gas.base_wei = 10 ** 7
        rec, seen = [], []
        eng.j = lambda k, **kw: rec.append((k, kw)) or {}

        def again(env):
            seen.append(env.deadline)
            eng.m1.cut = "планы"
            return []
        eng.m1.again = again
        eng.m1_again()
        assert seen == []                                               # очередь пуста — не зовём
        eng.m1.again_q["k"] = object()
        t0 = time.perf_counter()
        eng._on_head(eng.feed.head)
        assert len(seen) == 1 and t0 < seen[0] <= time.perf_counter() + eng.cfg.m1.budget_ms / 1000
        ev = [kw for k, kw in rec if k == "m1_eval"]
        assert ev and ev[-1]["kind"] == "again" and ev[-1]["cut"] == "планы"
        eng.control.paused = lambda: "STOP"
        eng.m1_again()
        eng.control.paused = lambda: ""
        eng.m1_virtual = False                                          # бой без Lite V3
        eng.m1_again()
        assert len(seen) == 1
    finally:
        await eng.close()


async def test_each_revert_goes_to_tg_without_window(tmp_path):
    """Ревью 17.12: каждый откат (`vt_revert`) — в TG; прочие тревоги одного вида — не чаще раза в 5 мин."""
    eng = MorphoEngine(cfg_at(tmp_path))
    sent: list[str] = []
    eng.tg.send = lambda text, level="g": sent.append((level, text))
    for _ in range(3):
        eng.j("vt_revert", key="m1:x", cost_eth=0.4)
    eng.j("feed_gap", frm=1, upto=2)
    eng.j("feed_gap", frm=3, upto=4)
    assert sum("Откат выстрела" in t for _l, t in sent) == 3 and sum("Дыра в логах" in t for _l, t in sent) == 1
    assert {lv for lv, t in sent if "Откат" in t} == {"r"} and all("Что сделать" in t for _l, t in sent)


async def test_sim_fail_or_unprofitable_worst_point_blocks_plan(tmp_path):
    """Слой 1: симуляция в худшей точке откатилась или прибыль не покрывает газ по ставке после замены — плана нет ни в
    журнале тени, ни у исполнителя; причина — `m1_sim_fail`. Нет узлов симуляции — тоже не ставим."""
    from chain.feed import Head
    from exec.preflight import SimOut
    from exec.vt_lane import Plan
    eng = MorphoEngine(cfg_at(tmp_path))
    try:
        eng.feed.head = Head(n=100, hash="0x", ts=1_797_500_000, ms=0, base_fee=10 ** 7, exact=False, src="t", t_recv=0.0)
        eng.gas.base_wei = 10 ** 7
        rec = []
        eng.j = lambda k, **kw: rec.append((k, kw)) or {}
        meta = {"mode": "transmit", "klass": "b0", "market": "0x" + "7" * 64, "borrower": MB.ALICE, "agg": AGG_D,
                "round": 77, "block0": 100, "tip_gwei": 100.0, "edge_wei": 10 ** 17, "x": 0.05, "a_move": 0.0,
                "seized": 10 ** 8, "part": 1.0, "gas_exp": 400_000, "pools": [], "feed2": {}, "worst": {},
                "loan": MB.LOAN, "wpl": 1.0}
        pl = Plan(key="m1:x", role="m1", to="0x" + "00" * 20, data=b"", gas_limit=540_000, tip_wei=100 * 10 ** 9,
                  preds=lambda ub: [], meta=meta)
        outs = iter([SimOut(False, "худшая точка — откат: ProfitTooLow", gas=450_000),
                     SimOut(True, gas=450_000, profit=10 ** 16),                 # 0.01 ETH < 450k × ~120 gwei
                     SimOut(True, gas=450_000, profit=10 ** 17)])

        class Pre:
            stats: dict = {}

            async def check(self, *a):
                return next(outs)
        eng.pre = Pre()
        for _ in range(3):
            await eng._m1_place(pl, eng.m1_env())
        fails = [kw for k, kw in rec if k == "m1_sim_fail"]
        assert len(fails) == 2 and "ProfitTooLow" in fails[0]["why"] and "не покрывает" in fails[1]["why"]
        assert [k for k, _ in rec].count("m1_plan") == 1 and not eng.m1_inflight
        eng.pre = None
        await eng._m1_place(pl, eng.m1_env())
        assert rec[-1][0] == "m1_sim_fail" and "нет узлов" in rec[-1][1]["why"]   # тень: план — в журнал (уже был)
        eng.m1_virtual = False
        n = len(rec)
        await eng._m1_place(pl, eng.m1_env())
        assert [k for k, _ in rec[n:]] == ["m1_sim_fail"] and not eng.lane.standing     # бой без узлов — не ставим
    finally:
        await eng.close()


async def test_m1_revert_quarantine_then_pause_and_owner_clears(tmp_path):
    """Слой 4 (аудит §9.5): первый откат — причина в карантин (выход/газ — пулы маршрута вон из маршрутов, Morpho —
    рынок), второй за сутки — пауза (data/PAUSE); карантин переживает рестарт; файл удалён — снят."""
    from engines.morpho import MorphoEngine
    from exec.vt_lane import Plan
    eng = MorphoEngine(cfg_at(tmp_path))
    rec = []
    eng.j = lambda k, **kw: rec.append((k, kw)) or {}
    try:
        pool_a = "0x" + "ab" * 20
        pl = Plan(key="m1:x:y", role="m1", to="0x" + "00" * 20, data=b"", gas_limit=1, tip_wei=1, preds=lambda ub: [],
                  meta={"pools": [pool_a], "market": "0x" + "7" * 64})
        eng._m1_revert(pl, {"cause": "выход", "hash": "0x1", "cost_eth": 0.1})
        assert pool_a in eng.pools.banned and not eng.control.paused() and rec[-1][0] == "m1_quarantine"
        assert eng.pools.for_pair("a", "b") == []
        eng._m1_revert(pl, {"cause": "morpho", "hash": "0x2", "cost_eth": 0.01})
        assert "0x" + "7" * 64 in eng.m1.banned and eng.control.paused() and rec[-1][0] == "m1_pause"
        eng2 = MorphoEngine(cfg_at(tmp_path))                     # рестарт — карантин с диска
        assert pool_a in eng2.pools.banned and len(eng2.quar["reverts"]) == 2
        eng2.quar_file.unlink()
        eng2._quar_load()
        assert not eng2.pools.banned and not eng2.m1.banned
        await eng2.close()
    finally:
        await eng.close()
