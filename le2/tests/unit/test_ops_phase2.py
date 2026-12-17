"""Снимок, TG-команды, дочитка логов, чтение пулов, диспетчер логов движка, бюджет параметров."""
import gzip
import time

from eth_abi import encode

from chain.feed import Feed
from dex import pools as P
from ops import config as cfgmod
from ops import snapshot
from ops.tg import TG
from ops.tg_bot import Bot
from tests.unit.fakes import FakeChain, addr_word, clock_now, log, word


def test_snapshot_atomic_roundtrip(tmp_path):
    path = tmp_path / "data" / "book.json.gz"
    assert snapshot.load(path) is None
    assert snapshot.save(path, {"block": 5, "morpho": {"pos": {}}}) > 0
    assert snapshot.load(path) == {"block": 5, "morpho": {"pos": {}}} and not list(path.parent.glob("*.tmp"))
    path.write_bytes(b"not gzip")                               # битый снимок = холодный старт, не падение
    assert snapshot.load(path) is None
    with gzip.open(path, "wt") as f:
        f.write("[1,2]")
    assert snapshot.load(path) is None


async def test_bot_access_confirm_and_errors():
    """17.12: посторонним — молчание; кнопка «s:» = команда; опасная — кнопкой «подтвердить» того же пользователя;
    постоянные кнопки внизу — подписи → команды; ошибка команды не роняет бота."""
    calls = []

    async def rounds(a):
        return f"раунды {a}"

    def boom(_a):
        raise ValueError("x")
    bot = Bot(TG("", ""), {"pause": ("пауза", lambda a: calls.append(a) or "ok", False),
                           "rounds": ("аудит", rounds, False), "kill": ("стоп", lambda a: "killed", True),
                           "boom": ("", boom, False)}, allowed={7, 8}, keys=[[("⏸ Пауза", "pause")]])
    assert await bot.handle(1, "/pause 5") is None and bot.stats["denied"] == 1 and not calls
    assert "/pause — пауза" in await bot.handle(7, "/help")
    assert await bot.handle(7, "/pause@le2_bot 5") == "ok" and calls == ["5"]
    assert await bot.handle(7, "⏸ Пауза") == "ok" and calls == ["5", ""]
    assert await bot.press(7, "s:rounds cbBTC") == "раунды cbBTC" and await bot.handle(7, "привет") is None
    assert "Не знаю команды /nope" in await bot.handle(7, "/nope")
    ask = await bot.handle(7, "/kill")
    tok = ask.kb[0][0][1].split(":")[1]
    assert ask.kb[0][0][1].startswith("ok:") and await bot.press(8, f"ok:{tok}") == "Подтверждение устарело — повторите команду"
    assert await bot.press(7, f"ok:{tok}") == "killed" and await bot.press(7, f"ok:{tok}") is None   # второй тап — молча
    ask = await bot.handle(7, "/kill")
    assert await bot.press(7, "no:" + ask.kb[0][0][1].split(":")[1]) == "Отменено: /kill"
    assert "Ошибка /boom: ValueError" in await bot.handle(7, "/boom") and bot.stats["errors"] == 1
    await bot.run()                                             # TG не настроен — молча выходит


def mk_feed(c, limits=None):
    return Feed(chain_id=8453, ws_heads=[], ws_logs=[], read=c, logs=FakeLogs(c), clock=clock_now(),
                logs_limits=limits or {"n1": (10, 2)})


class FakeLogs:
    def __init__(self, c):
        self.c = c
        self.nodes = [type("N", (), {"host": "n1", "url": "https://n1", "fail_until": 0.0})()]

    def order(self):
        return list(self.nodes)

    async def call(self, method, params, timeout=None, nodes=None):
        return await self.c.call(method, params)


async def test_backfill_chunks_by_node_limits_and_stops_on_failure():
    c = FakeChain()
    addrs = ["0x" + f"{i:02x}" * 20 for i in (1, 2, 3)]
    c.logs = [log(addrs[i % 3], ["0x" + "aa" * 32], block=100 + i, tx="0x" + f"{i:064x}", log_idx=i) for i in range(35)]
    f = mk_feed(c)
    f.set_addresses(addrs)
    got = []
    f.on_log(got.append)
    assert await f.backfill(100, 134) == 134 and len(got) == 35
    assert [int(x["blockNumber"], 16) for x in got] == sorted(int(x["blockNumber"], 16) for x in got)
    reqs = [p[0] for m, p in c.calls if m == "eth_getLogs"]
    assert len(reqs) == 4 * 2 and all(len(r["address"]) <= 2 for r in reqs)                # ≤10 блоков, ≤2 адреса
    assert all(int(r["toBlock"], 16) - int(r["fromBlock"], 16) < 10 for r in reqs)
    assert await f.backfill(100, 134) == 134 and len(got) == 35                            # повтор — дедуп
    c.fail = True
    assert await f.backfill(200, 260) is None and f.stats["reconcile_fail"] == 1           # дыру не перешагиваем
    assert await f.backfill(300, 200) == 200


async def test_pools_read_state_and_tick_window():
    c = FakeChain()
    pool, t0, t1 = "0x" + "a1" * 20, "0x" + "c0" * 20, "0x" + "d0" * 20
    c.view(pool, P.S_T0, addr_word(t0))
    c.view(pool, P.S_T1, addr_word(t1))
    c.view(pool, P.S_SPACING, word(10))
    c.view(pool, P.S_SLOT0, word(2 ** 96) + word(-25) + word(0) * 4)
    c.view(pool, P.S_LIQ, word(10 ** 18))
    c.view(pool, P.S_FEE, word(500))
    c.view(t0, P.S_BAL, word(7))
    c.view(t1, P.S_BAL, word(9))
    # инициализированы тики −100 и +200 (сжатые −10 и 20): слово −1 бит 246, слово 0 бит 20
    c.view(pool, P.S_BITMAP, lambda a, s: word({-1: 1 << 246, 0: 1 << 20}.get(int.from_bytes(a[:32], "big", signed=True), 0)))
    c.view(pool, P.S_TICKS, lambda a, s: word(1) + word({-100: 5, 200: -5}[int.from_bytes(a[:32], "big", signed=True)]))
    ps = P.Pools(c, c.MC, [{"pool": pool, "venue": "uniswap"}, {"pool": "0x" + "ee" * 20, "venue": "pancake"}], window_ticks=300)
    assert await ps.load_static(1) == 1 and [p.addr for p in ps.for_pair(t1, t0)] == [pool]
    assert await ps.refresh(1) == 1 and await ps.refresh_ticks(1) == 1
    p = ps.fresh(pool, 30)
    assert (p.tick, p.liq, p.fee, p.bal0, p.bal1) == (-25, 10 ** 18, 500, 7, 9)
    assert p.ticks == [-100, 200] and p.net == {-100: 5, 200: -5} and p.lo <= -325 and p.hi >= 275
    assert ps.fresh(pool, 30, now=time.time() + 60) is None and ps.fresh("0x" + "ee" * 20, 30) is None
    c.views[(pool, P.S_TICKS)] = None                           # тик не прочитан → окно не обновляется (fail-closed)
    assert await ps.refresh_ticks(2) == 0 and ps.stats["ticks_bad"] == 1


def test_config_phase2_sections_and_budget():
    cfg = cfgmod.load("base", "/nonexistent")
    assert cfgmod.param_count(cfg) <= cfgmod.MAX_PARAMS
    assert cfg.morpho.address.lower() == "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb" and len(cfg.dex.mids) == 4
    assert cfg.audit.atlas == "0x583dcfef0d240dc80753f0f0b26513fee27d9b77" and cfg.tg_users == []


async def test_engine_log_dispatch_audits_before_book_applies(tmp_path):
    """Порядок в диспетчере: аудитор снимает «была ли цель в книге» ДО того, как книга применит Liquidate."""
    from engines.observer import Observer
    from protocols.morpho import book as B
    from tests.unit import test_morpho_book as MB
    cfg = cfgmod.load("base", "/nonexistent").model_copy(update={"root": tmp_path})
    (tmp_path / "networks" / "base").mkdir(parents=True)
    (tmp_path / "networks" / "base" / "pools.json").write_text("[]")
    eng = Observer(cfg)
    try:
        seen = []
        eng.auditor.on_liq = lambda proto, ev, pre: seen.append((proto, ev["borrower"], pre["in_book"]))
        mid = MB.MID
        eng.morpho.markets[mid] = B.Market(mid, MB.LOAN, MB.COLL, MB.ORACLE, MB.IRM, MB.LLTV, tba=MB.TBA, tbs=MB.TBS, price=MB.PRICE)
        eng.morpho.pos[(mid, MB.ALICE)] = B.Pos(MB.shares_for(50_000), 10 ** 8, 1)
        t = MB.T["Liquidate"]
        eng._on_log(log(eng.morpho.morpho, [t, mid, "0x" + "00" * 12 + "99" * 20, "0x" + "00" * 12 + MB.ALICE[2:]],
                        word(1) + word(MB.shares_for(50_000)) + word(10 ** 8) + word(0) + word(0), block=9))
        assert seen == [("morpho", MB.ALICE, True)] and eng.morpho.pos[(mid, MB.ALICE)].shares == 0
        cmds = eng.commands()
        assert {"status", "pause", "resume", "book", "rounds", "profit", "levels", "rpc", "restart"} <= set(cmds)
        assert cmds["resume"][2] and cmds["restart_engine"][2] and cmds["quar_clear"][2] and not cmds["pause"][2]
        assert "пауза 5 мин" in cmds["pause"][1]("5") and eng.control.paused() == "пауза из TG"
        assert "снята" in cmds["resume"][1]("") and "движок" in cmds["status"][1]("")
        assert "ликвидаций нет" in await eng.commands()["rounds"][1]("")
    finally:
        await eng.close()


async def test_reconcile_gap_is_reported_and_cursor_is_settable():
    c = FakeChain()
    seen = []
    f = Feed(chain_id=8453, ws_heads=[], ws_logs=[], read=c, logs=FakeLogs(c), clock=clock_now(),
             logs_limits={"n1": (10, 2)}, log=lambda k, **kw: seen.append((k, kw)))
    f.set_addresses(["0x" + "01" * 20])
    f.start_from(1000)
    gaps = []
    f.on_gap(lambda a, b: gaps.append((a, b)))
    f.on_gap(lambda a, b: 1 / 0)                                # сбой потребителя не стопорит курсор
    assert f.cursor == 1000
    await f._reconcile(1052)                                    # 50 блоков ≤ 10 кусков — без дыры
    assert f.cursor == 1050 and not seen
    await f._reconcile(1301)                                    # 249 блоков > 100: дыра названа, а не проглочена
    assert f.cursor == 1299 and seen[0][0] == "feed_gap" and seen[0][1]["skipped"] == f.stats["gap_skipped"] == 148
    assert gaps == [(1051, 1199)] and seen[1][0] == "gap_cb_error"


async def test_watchdog_reports_slow_loop_with_moment():
    """G19: замер задержки цикла выше 200 мс — отдельное событие с местом остановки (стек цикла снят из потока),
    не только максимум за час."""
    import asyncio
    import threading
    import time as _t
    from ops.control import Watchdog
    got: list[tuple[float, str]] = []
    wd = Watchdog(30.0, on_slow=lambda ms, where: got.append((ms, where)))
    stop = threading.Event()

    def sampler():                                   # то же, что делает поток сторожа раз в 50 мс
        while not stop.is_set():
            wd.sample()
            _t.sleep(0.02)
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    task = asyncio.create_task(wd.pulse(period=0.01))
    await asyncio.sleep(0.03)
    _t.sleep(0.25)                                   # синхронная работа в цикле событий
    await asyncio.sleep(0.05)
    task.cancel()
    stop.set()
    th.join()
    assert len(got) == 1 and got[0][0] > 200 and wd.take_lag() > 200
    assert "tests/unit/test_ops_phase2.py:" in got[0][1] and "test_watchdog_reports_slow_loop_with_moment" in got[0][1]


def _frame_from(path: str, name: str, inner=None):
    """Кадр функции `name`, «живущей» в файле `path` (для проверок места остановки без настоящих библиотек)."""
    import sys
    ns: dict = {"sys": sys, "inner": inner}
    exec(compile(f"def {name}():\n    return inner() if inner else sys._getframe()\n", path, "exec"), ns)
    return ns[name]()


def test_where_skips_venv_libs_and_sees_other_thread_when_loop_idles(monkeypatch):
    """Ревью G19: библиотека из `.venv` внутри le2 — не код le2; главный поток в селекторе — место берётся у потоков."""
    import time as _t
    from ops import control as C
    lib = _frame_from(C._ROOT + ".venv/lib/python3.12/site-packages/eth_abi/decoding.py", "decode")
    w, under = C._where(lib)
    assert w.startswith("tests/unit/test_ops_phase2.py:") and under == "decoding:decode"
    idle = _frame_from("/usr/lib/python3.12/selectors.py", "select")
    worker = _frame_from(C._ROOT + "ops/snapshot.py", "save")
    wd = C.Watchdog(30.0)
    wd.loop_tid, wd.due = 1, _t.monotonic() - 1.0
    monkeypatch.setattr(C.sys, "_current_frames", lambda: {1: idle, 2: worker})
    wd.sample()
    wd.sample()
    assert C._fmt(wd.where).startswith("поток ops/snapshot.py:2 save ×2")


def test_where_counts_samples_per_place_and_caps_places():
    from ops import control as C
    where = {"a.py:1 f": [2, ""], "b.py:2 g": [5, "json:dumps"]}
    assert C._fmt(where) == "b.py:2 g ×5 < json:dumps | a.py:1 f ×2"
    assert C._fmt({}) == "?"


async def test_watchdog_names_long_gc_in_slow_loop():
    """17.12: полная сборка мусора держит GIL — сторож снимает одну выборку в случайном месте. Длительная сборка (≥ 20 мс)
    за время пульса попадает в место остановки первой; короткие — нет."""
    import asyncio
    import gc
    import time as _t
    from ops.control import Watchdog
    got: list[tuple[float, str]] = []
    wd = Watchdog(30.0, on_slow=lambda ms, where: got.append((ms, where)))
    try:
        task = asyncio.create_task(wd.pulse(period=0.01))
        await asyncio.sleep(0.03)
        wd._gc("start", {"generation": 2})
        _t.sleep(0.25)                               # «сборка» в цикле событий
        wd._gc("stop", {"generation": 2})
        wd._gc("start", {"generation": 0})
        wd._gc("stop", {"generation": 0})            # мгновенная — не в счёт
        await asyncio.sleep(0.05)
        task.cancel()
    finally:
        gc.callbacks.remove(wd._gc)
    assert len(got) == 1 and got[0][1].startswith("gc gen2 2") and "gen0" not in got[0][1]
