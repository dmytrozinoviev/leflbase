"""Бот 17.12: оформление, тревоги, деньги по квитанциям, тень, и смоук — каждый экран рисуется на заполненном
наблюдателе и снимке движка, каждая кнопка ведёт на существующую команду."""
from __future__ import annotations

import asyncio
import json
import time

from bot import alerts as A
from bot import fmt as F
from bot import ledger as L
from bot import state as S
from engines.morpho import MorphoEngine
from engines.observer import Observer
from oracle.aggregators import Feed
from ops.tg_bot import Screen
from protocols.morpho import book as B
from tests.unit import test_morpho_book as MB
from tests.unit.test_engines import cfg_at

AGG, PX = "0x" + "d1" * 20, MB.PROXY


def test_fmt_links_money_and_split():
    h = "0x" + "ab" * 32
    assert F.SCAN + "/tx/" + h in F.tx(h) and F.SCAN + "/address/" in F.addr("0x" + "11" * 20)
    assert F.esc("<a&b>") == "&lt;a&amp;b&gt;" and F.tr_day(F.day_start("2026-12-17")) == "2026-12-17"
    assert F.tr_day(F.day_start("2026-12-17") - 1) == "2026-12-16"
    m = F.Money("usd", 3000.0)
    assert m(0.5) == "$1 500" and m.toggle() == "eth" and F.Money("eth", None)(0.5).startswith("0.5")
    parts = F.split("<pre>" + "x\n" * 3000 + "</pre>", 4000)
    assert len(parts) > 1 and all(p.count("<pre>") == p.count("</pre>") for p in parts)
    s = F.Screen("t", [F.go("a", "status")], about="что показывает")
    assert "<blockquote expandable>ℹ️ что показывает</blockquote>" in s and s.kb == [[("a", "s:status")]]


def test_alerts_have_level_and_todo():
    for kind in A.ALERTS:
        level, text = A.render(kind, {}, "17.12 20:00")
        assert level in ("r", "y", "g") and "👉 Что сделать:" in text and "🕐 17.12 20:00" in text
    assert A.render("vt_revert", {"key": "m1:x", "cost_eth": 0.001}, "")[0] == "r" and A.render("nope", {}, "") is None


async def test_ledger_days_money_by_receipts(tmp_path):
    j = tmp_path / "journal"
    j.mkdir()
    t = time.time()
    recs = [{"t": t, "k": "vt_landed", "key": "m1:0xabc:0xdef", "status": 1, "cost_wei": 10 ** 15, "gain_eth": 0.05},
            {"t": t, "k": "vt_landed", "key": "m1:0xabc:0x1", "status": 0, "cost_wei": 2 * 10 ** 15},
            {"t": t, "k": "vt_landed", "key": "probe:1", "status": 1, "cost_wei": 10 ** 14}]
    (j / "journal-x.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in recs))
    tail = L.Tail(j)
    assert L.days(tail) == {}                                   # до первого чтения в потоке цикл журнал не читает
    await tail.prime()
    d = L.days(tail)[F.tr_day(t)]
    assert abs(d["m1"] - 0.049) < 1e-9 and abs(d["revert"] + 0.002) < 1e-9 and abs(d["other"] + 0.0001) < 1e-9
    assert d["n"] == 1 and d["rv"] == 1 and abs(d["tot"] - 0.0469) < 1e-9


async def _setup(tmp_path):
    cfg = cfg_at(tmp_path)
    o, e = Observer(cfg), MorphoEngine(cfg)
    m = B.Market(MB.MID, MB.LOAN, MB.COLL, MB.ORACLE, MB.IRM, MB.LLTV, loan_sym="USDC", coll_sym="cbBTC", loan_dec=6,
                 coll_dec=8, tba=MB.TBA, tbs=MB.TBS, price=MB.PRICE)
    m.feeds = ((PX, 1),)
    m.feed_ans = {PX: 60_000 * 10 ** 8}
    for b in (o.morpho, e.morpho):
        b.markets[MB.MID] = m
        b.by_market[MB.MID] = {MB.ALICE, MB.BOB}
        b.by_proxy[PX] = {MB.MID}
        b.pos[(MB.MID, MB.ALICE)] = B.Pos(MB.shares_for(50_000), 10 ** 8, 1)       # $60k залога, $50k долга
        b.pos[(MB.MID, MB.BOB)] = B.Pos(MB.shares_for(10_000), 10 ** 8, 1)
        b.rebuild(m)
    f = Feed(proxy=PX, agg=AGG, kind="dual", desc="BTC / USD", answer=60_000 * 10 ** 8, layout_ok=True)
    for x in (o, e):
        x.feeds.by_proxy[PX] = f
        x.feeds.by_agg[AGG] = [f]
    from types import SimpleNamespace
    o.moonwell.markets["mUSDC"] = SimpleNamespace(underlying=MB.LOAN, price=10 ** 30)   # прямая цена токена займа
    o.auditor.px = {MB.LOAN: 1e-6, MB.COLL: 6e-4, "0x4200000000000000000000000000000000000006": 3000 / 1e18}
    S.write(cfg.data_dir / "morpho" / "state.json", S.engine_state(e))
    ej = cfg.data_dir / "morpho" / "journal"
    ej.mkdir(parents=True, exist_ok=True)
    t = time.time()
    (ej / "journal-a.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in [
        {"t": t, "k": "m1_plan", "key": f"m1:{MB.MID[:18]}:{MB.ALICE}", "market": MB.MID, "borrower": MB.ALICE,
         "agg": AGG, "round": 5, "mode": "react", "klass": "b0", "tip_gwei": 50, "edge_eth": 0.01, "head": 10, "block0": 8},
        {"t": t, "k": "m1_sim_fail", "why": "откат", "ms": 40},
        {"t": t, "k": "vt_landed", "key": f"m1:{MB.MID[:18]}:{MB.ALICE}", "status": 1, "cost_wei": 10 ** 14,
         "gain_eth": 0.02, "hash": "0x" + "ab" * 32, "block": 9, "idx": 1, "meta": {"market": MB.MID, "mode": "react"}}]))
    o.j("audit_liq", proto="morpho", market=MB.MID, pair="cbBTC/USDC", bonus_usd=120.0, taker="rival", agg=AGG,
        round_id=5, klass="tail", d_unlock=2, tip_gwei=30.0, tx="0x" + "cd" * 32, sender="0x" + "77" * 20, in_book=True,
        borrower=MB.ALICE, block=12)
    await o.botx.etail.prime()
    await o.botx.otail.prime()
    return o, e


async def test_every_screen_renders_and_buttons_lead_to_commands(tmp_path):
    o, e = await _setup(tmp_path)
    try:
        cmds = o.commands()
        skip = {"restart_obs", "restart_engine", "quar_clear", "pause", "resume", "mute"}
        seen_buttons: set[str] = set()
        for name, (_d, fn, _c) in cmds.items():
            if name in skip:
                continue
            for arg in ("", "usd", "up", "30", "m"):
                out = fn(arg)
                if hasattr(out, "__await__"):
                    out = await out
                text = str(out)
                assert text and "None" not in text and "Traceback" not in text, (name, arg, text)
                if isinstance(out, Screen):
                    seen_buttons |= {cb[2:].split()[0] for row in out.kb for _l, cb in row if cb.startswith("s:")}
        assert seen_buttons <= set(cmds), seen_buttons - set(cmds)
        lv = await cmds["levels"][1]("")
        assert "BTC / USD" in lv and "−3.25%   1 50.0k  2.2k 100% 🐋" in lv and "−3.00%" not in lv   # 0.25% шаг, свёрнуто
        assert "BTC −3%               0" in await cmds["stress"][1]("") and "−3.10%" in cmds["near"][1]("")
        st = await cmds["stress"][1]("BTC -10")
        assert "BTC -10%" in st
        pr = cmds["profit"][1]("7 eth")
        assert "0.0199" in pr and "👻" in pr
        assert "заглушены" in cmds["mute"][1]("30m") and (o.cfg.data_dir / "MUTE").exists()
        assert "тишина снята" in cmds["mute"][1]("off")
    finally:
        await o.close()
        await e.close()


async def test_restart_refused_in_pour_and_digest(tmp_path):
    o, e = await _setup(tmp_path)
    try:
        from audit.round_auditor import RoundRec
        from bot import pushes as P
        o.feed.head = type("H", (), {"n": 100, "t_recv": time.time()})()
        o.auditor.rounds[(AGG, 6)] = RoundRec(AGG, 6, "BTC / USD", "dual", 1, 95, "0x", 0, targets={("m", "x", "y"): 1.0})
        o.clock.ts = lambda n: time.time() - (100 - n) * 0.2
        assert o.botx.pour_now() == ""                              # пыльный раунд ($1) — не пролив
        o.auditor.rounds[(AGG, 6)].targets = {("morpho", MB.MID, "y"): 120.0}
        assert "⛔" in o.commands()["restart_engine"][1]("") and not (o.cfg.data_dir / "morpho" / "RESTART").exists()
        txt = P.digest_text(o.botx, F.tr_day(time.time()))
        assert "Сутки" in txt and "👻" in txt
    finally:
        await o.close()
        await e.close()


async def test_board_splits_by_length_and_holds_on_429(tmp_path):
    from ops.tg import MAX_LEN, TG
    tg = TG("t", "1", users=[2])
    calls = []

    async def call(text, chat, mid=None, markup=None):
        calls.append((chat, mid, len(text)))
        if tg.hold_until:
            tg.last_err = "429"
            return None
        return mid or 10 + len(calls)
    tg.call = call
    line = "x" * 450
    for _ in range(12):
        await tg._board_item("r:1", "head", line)
    assert all(len(b.html()) <= MAX_LEN for b in tg.boards.values()) and "(продолжение)" in tg.boards["r:1"].head
    tg.hold_until = time.time() + 60                            # 429: доски ждут, сообщения не плодятся
    n = len(calls)
    await tg._flush_boards()
    assert len(calls) == n
    tg.hold_until = 0.0
    b = tg.boards["r:1"]
    await tg._flush_one(b)                                      # дошло: у доски есть сообщения в обоих чатах
    assert not b.dirty and len(b.mids) == 2
    n = len(calls)
    b.dirty, tg.hold_until = True, 1.0                          # правка не дошла (не «not found») — новое не шлём
    await tg._flush_one(b)
    assert b.dirty and all(m is not None for _c, m, _n in calls[n:])


async def test_gain_signed_and_restart_waits_for_standing(tmp_path):
    from bot import pushes as P
    o, e = await _setup(tmp_path)
    try:
        owner = "0x" + "0e" * 20
        e.pre = type("Pre", (), {"owner": owner})()
        e.wei_per = lambda tok: 1e12 if tok == MB.LOAN else None     # 1 USDC (1e6) = 1e18 wei
        tr = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        pad = lambda a: "0x" + "00" * 12 + a[2:]                     # noqa: E731
        logs = [{"address": MB.LOAN, "topics": [tr, pad("0x" + "33" * 20), pad(owner)], "data": hex(3 * 10 ** 6)},
                {"address": MB.LOAN, "topics": [tr, pad(owner), pad("0x" + "33" * 20)], "data": hex(10 ** 6)},
                {"address": MB.COLL, "topics": [tr, pad("0x" + "33" * 20), pad(owner)], "data": hex(5)}]
        plan = type("P", (), {"key": "m1:x"})()
        g = P.gain(e, plan, {"status": "0x1", "logs": logs})
        assert g["gain_eth"] == 2.0 and g["gain_unpriced"] == [MB.COLL]
        assert P.gain(e, type("P", (), {"key": "probe:1"})(), {"status": "0x1", "logs": logs}) == {}
        e.pre = None
        assert "gain_err" in P.gain(e, plan, {"status": "0x1", "logs": logs})
        import asyncio
        from bot import state as S2
        flag = e.data / "RESTART"
        e.lane.standing["m1:x"] = object()
        S2.STATE_S = 0.01
        task = asyncio.create_task(S2.engine_loop(e, e.data / "state.json", flag))
        await asyncio.sleep(0.03)
        flag.write_text("TG")
        await asyncio.sleep(0.1)
        assert flag.exists() and not task.done()                    # стоит tx — выход отложен
        task.cancel()
    finally:
        S2.STATE_S = 5
        await o.close()
        await e.close()


async def test_keyed_names_quotas_and_day_counter_survive_restart(tmp_path):
    from chain import rpc
    from ops import config as cfgmod
    from bot import tech as T
    assert cfgmod._keyed("infura-a=https://base.infura.io/v3/AAA, https://base.infura.io/v3/BBB") == \
        ["https://base.infura.io/v3/AAA", "https://base.infura.io/v3/BBB"]
    assert rpc.KEY_NAMES["https://base.infura.io/v3/AAA"] == "infura-a"
    assert rpc.KEY_NAMES["https://base.infura.io/v3/BBB"] == "base.infura.io#2"       # два ключа хоста — разные строки
    assert rpc.Node("https://base.infura.io/v3/AAA").host == "infura-a"
    assert cfgmod._keyed("https://x.example/rpc?apikey=K") == ["https://x.example/rpc?apikey=K"]   # «=» в query — не имя
    assert T._hosts(["https://base.infura.io/v3/AAA", "https://base.infura.io/v3/BBB"]) == ["infura-a", "base.infura.io#2"]
    q = {"keys": {"infura-a": {"day": 30000, "shared": "арб"}}, "providers": [{"match": "infura.io", "name": "Infura", "day": 25000}]}
    assert T._quota(q, "infura-a", "https://base.infura.io/v3/AAA") == ("infura-a", 30000, "арб")
    assert T._quota(q, "base.infura.io#2", "https://base.infura.io/v3/BBB")[1:] == (25000, "")
    day = time.strftime("%Y-%m-%d", time.gmtime())
    rpc._DAY.clear()
    rpc._DAY[day] = __import__("collections").Counter({"infura-a": 7})
    f = tmp_path / "rpc_day.json"
    rpc.day_save(f)
    rpc._DAY.clear()
    rpc.day_load(f)                                             # рестарт: счёт дня не обнуляется
    assert rpc._DAY[day]["infura-a"] == 7
    rpc._DAY.clear()
    rpc.KEY_NAMES.clear()


async def test_review_1812_pause_quarantine_long_edit_names(tmp_path):
    """Ревью 18.12: /pause не укорачивает паузу «до разбора» и не снимает её нулём; «снять карантин» хранит счёт
    откатов; правка длинного экрана — новым сообщением; long-poll со своим таймаутом; имена в пушах; тревога по кошельку."""
    from ops.control import Control
    from ops.tg import MAX_LEN, TG
    from ops.tg_bot import Bot
    o, e = await _setup(tmp_path)
    try:
        cmds = o.commands()
        o.control.pause(10 ** 7, "m1: второй откат за сутки — до разбора владельцем")
        until = o.control.pause_until
        out = cmds["pause"][1]("30")
        assert "не укорачиваю" in out and o.control.pause_until == until
        assert "> 0" in cmds["pause"][1]("0") and o.control.paused().startswith("m1:")
        o.control.resume()
        assert "пауза 30" in cmds["pause"][1]("30") and o.control.paused() == "пауза из TG"
        assert "пауза 90" in cmds["pause"][1]("90")                       # продлить можно
        assert "не укорачиваю" in cmds["pause"][1]("10")
        o.control.resume()
        c2 = Control(o.control.stop_file)                                 # другой процесс видит файл
        assert c2.pause(5, "x", extend_only=True) and c2.paused() == "x"

        q = o.cfg.data_dir / "morpho" / "QUARANTINE.json"
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(json.dumps({"pools": ["0xaa"], "markets": ["0xbb"], "reverts": [time.time()]}))
        assert "в счёте — 1" in cmds["quar_clear"][1]("")
        assert json.loads(q.read_text()) == {"pools": [], "markets": [], "reverts": json.loads(q.read_text())["reverts"]}
        assert len(json.loads(q.read_text())["reverts"]) == 1
    finally:
        await o.close()
        await e.close()

    tg = TG("t", "1")
    sent = []

    async def api(method, payload, timeout_s=None):
        sent.append((method, len(payload.get("text", "")), payload.get("message_id"), timeout_s))
        return 200, {"message_id": 77}, ""
    tg._api = api
    assert await tg.call("x" * (MAX_LEN + 500), "1", mid=5) == 77
    assert len(sent) >= 2 and {m for m, *_ in sent} == {"sendMessage"} and all(n <= MAX_LEN for _m, n, _i, _t in sent)
    sent.clear()
    assert await tg.call("short", "1", mid=5) == 77 and sent[0][0] == "editMessageText" and sent[0][2] == 5

    bot = Bot(tg, {"pause": ("пауза", lambda a: "ok", False)}, {1, 2}, names={1: "Дима", 2: "Андрей"},
              announce=frozenset({"pause"}))
    sent.clear()
    await bot._run("pause", "30", user=1)
    assert any(m == "sendMessage" for m, *_ in sent)
    got = []

    async def send_now(text, chat=None, markup=None):
        got.append((str(text), chat))
        return True
    tg.send_now = send_now
    await bot._run("pause", "30", user=2)
    assert got and got[0][0].startswith("👤 Андрей: /pause 30") and got[0][1] == "1"
    assert "&amp;" not in str(await bot.handle(1, "/x<y"))                # без двойного экранирования

    polls = []

    async def api2(method, payload, timeout_s=None):
        polls.append((method, timeout_s))
        if timeout_s is None:
            return 200, [], ""                                            # старт: offset, setMyCommands
        raise asyncio.CancelledError
    tg._api = api2
    try:
        await bot.run()
    except asyncio.CancelledError:
        pass
    assert ("getUpdates", bot.poll_s + 10) in polls

    assert A.ALERTS["vt_no_funds"][0] == "r"


def test_tg_names_from_env(tmp_path):
    from ops import config as cfgmod
    env = tmp_path / ".env"
    env.write_text("LE2_TG_NAMES=111=Дима, 222333=Андрей,bad=x\n")
    assert cfgmod.load("base", env).tg_names == {111: "Дима", 222333: "Андрей"}


def test_pause_extend_only_broken_file_and_race(tmp_path):
    """Ревью 18.12: битый data/PAUSE — бессрочно до /resume (TG не ставит конечную); пауза длиннее, поставленная другим
    процессом между проверкой и записью, не перезаписывается."""
    from ops.control import Control
    c = Control(tmp_path / "STOP")
    c.pause_file.write_text("мусор")
    assert c.paused() == "файл data/PAUSE не читается" and not c.pause(600, "tg", extend_only=True)
    assert c.pause_file.read_text() == "мусор"
    c.resume()
    other = Control(tmp_path / "STOP")
    real_read = c._read

    def racing_read():                                  # движок ставит «до разбора» прямо перед записью TG
        if not other.pause_until:
            other.pause(10 ** 7, "m1: до разбора")
        real_read()
    c._read = racing_read
    assert not c.pause(30, "tg", extend_only=True) and other.paused() == "m1: до разбора"
    assert c.pause_file.read_text().endswith("m1: до разбора")


async def test_review_1812_group_chat_shadow_tip_and_cross_per_swap():
    """Ревью 18.12: в чужой группе бот молчит; «впереди» без ставки победителя — не знаем; доплата за первое
    пересечение тика — на каждый своп через общий пул."""
    from ops.tg import TG
    from ops.tg_bot import Bot
    from dex.router import tick_gas
    tg = TG("t", "1")
    sent = []

    async def api(method, payload, timeout_s=None):
        sent.append((method, payload.get("chat_id")))
        return 200, {"message_id": 1}, ""
    tg._api = api
    bot = Bot(tg, {"x": ("x", lambda a: "ok", False)}, {1, 2})
    await bot._update({"message": {"text": "/x", "chat": {"id": -100}, "from": {"id": 1}}})
    assert not [m for m, _c in sent if m == "sendMessage"]
    await bot._update({"message": {"text": "/x", "chat": {"id": 1}, "from": {"id": 1}}})
    assert ("sendMessage", "1") in sent

    by = L.plans_by([{"market": "m", "borrower": "b", "head": 1, "block0": 1, "tip_gwei": 5}])
    assert not L.match_one({"market": "m", "borrower": "b", "block": 2, "tip_gwei": None}, by, True, 150, 1500)["ahead"]
    assert L.match_one({"market": "m", "borrower": "b", "block": 2, "tip_gwei": 1}, by, True, 150, 1500)["ahead"]

    p = type("P", (), {"venue": "uniswap", "gas_k": 1.0})()
    assert tick_gas(p, 0, 2) == 0 and tick_gas(p, 1, 2) == 50_000 + 24_000
    assert tick_gas(p, 5, 2) == 2 * 50_000 + 5 * 24_000


async def test_review_1812_zone_defer_quarantine_file_and_unknown_tip(tmp_path):
    """Ревью 18.12 (3-й проход): зона откладывается раундом, но не дольше ZONE_MAX_DEFER_S; удалённый руками
    QUARANTINE.json не обнуляет счёт откатов; битый — не перезаписывается; неизвестная ставка победителя — так и пишем."""
    from bot import market as MK
    from bot import state as S2
    o, e = await _setup(tmp_path)
    try:
        r = {"dual": True, "atlas": False, "win_tip": None, "ahead": False,
             "plan": {"mode": "round", "klass": "b0", "tip_gwei": 12}}
        assert "неизвестна" in MK._plan_line(o.botx, r) and "позади" not in MK._plan_line(o.botx, r)

        e.quar = {"pools": ["0xaa"], "markets": [], "reverts": [time.time()]}
        e.quar_file.unlink(missing_ok=True)
        e._quar_load()
        assert e.quar["pools"] == [] and len(e.quar["reverts"]) == 1
        e.quar_file.parent.mkdir(parents=True, exist_ok=True)
        e.quar_file.write_text("{битый")
        e._quar_load()
        assert e._quar_bad and e.control.paused().startswith("m1:")
        e.control.resume()

        ticks = []
        e.zone.tick = lambda: ticks.append(time.time())
        e.m1_round_at = time.time()                                  # раунд только что — зона ждёт
        e.zone_at = time.time()
        S2.STATE_S, old = 0.01, S2.STATE_S
        try:
            task = asyncio.create_task(S2.engine_loop(e, e.data / "state.json", e.data / "RESTART"))
            await asyncio.sleep(0.3)
            assert not ticks                                         # отложена: раунд < 10 с назад
            e.zone_at = time.time() - S2.ZONE_MAX_DEFER_S - 1
            e.m1_round_at = time.time() - 2                          # раунд 2 с назад, но отсрочка вышла — считаем
            await asyncio.sleep(0.3)
            assert ticks
            task.cancel()
        finally:
            S2.STATE_S = old
    finally:
        await o.close()
        await e.close()


async def test_ledger_checkpoint_resumes_without_full_read(tmp_path):
    """Ревью 18.12: старт берёт выжимку с диска и дочитывает журнал с сохранённого места; деньги переживают удаление
    журнала; укороченный журнал — выжимке не верим, читаем заново."""
    j, ck = tmp_path / "journal", tmp_path / "ck.json"
    j.mkdir()
    t = time.time()
    line = lambda r: json.dumps(r, separators=(",", ":")) + "\n"                                  # noqa: E731
    f = j / "journal-a.jsonl"
    f.write_text(line({"t": t, "k": "vt_landed", "key": "m1:x", "status": 1, "cost_wei": 0, "gain_eth": 0.1})
                 + line({"t": t, "k": "heartbeat"}))
    a = L.Tail(j, ckpt=ck)
    await a.prime()
    assert ck.exists() and len(a.recs) == 2
    with f.open("a") as fh:
        fh.write(line({"t": t, "k": "vt_landed", "key": "m1:y", "status": 1, "cost_wei": 0, "gain_eth": 0.2}))
    b = L.Tail(j, ckpt=ck)
    b._read = lambda real=b._read: (setattr(b, "_from", dict(b.off)), real())[1]
    await b.prime()
    assert b._from == {"journal-a.jsonl": len(f.read_bytes()) - len(line({"t": t, "k": "vt_landed", "key": "m1:y",
                                                                           "status": 1, "cost_wei": 0, "gain_eth": 0.2}))}
    assert abs(L.days(b)[F.tr_day(t)]["m1"] - 0.3) < 1e-9
    f.unlink()                                                     # журнал удалили — деньги из выжимки остаются
    c = L.Tail(j, ckpt=ck)
    await c.prime()
    assert abs(L.days(c)[F.tr_day(t)]["m1"] - 0.3) < 1e-9
    f.write_text(line({"t": t, "k": "heartbeat"}))                # подменён короче смещения — читаем заново
    ck.write_text(json.dumps({"off": {"journal-a.jsonl": 10 ** 6}, "recs": []}))
    d = L.Tail(j, ckpt=ck)
    await d.prime()
    assert [r["k"] for r in d.recs] == ["heartbeat"]


async def test_review_1812_bad_quarantine_bans_now_and_zone_error_keeps_state(tmp_path):
    """Ревью 18.12 (4-й проход): при битом QUARANTINE.json откат всё равно сразу банит причину (отмена стоящих через неё),
    файл не перезаписывается; сбой зоны не глушит снимок движка; выжимка журналов пишется с набором видов."""
    from bot import state as S2
    from engines.morpho import M1_ROLE
    o, e = await _setup(tmp_path)
    try:
        e.quar_file.parent.mkdir(parents=True, exist_ok=True)
        e.quar_file.write_text("{битый")
        p = type("P", (), {"role": M1_ROLE, "key": "m1:k", "meta": {"pools": ["0xPP"], "market": "0xm"}})()
        e._m1_revert(p, {"cause": "exit", "hash": "0x1"})
        assert "0xpp" in e.pools.banned and e.quar_file.read_text() == "{битый" and e._quar_bad
        e.control.resume()

        def boom():
            raise RuntimeError("zone")
        e.zone.tick = boom
        e.m1_round_at = 0.0
        S2.STATE_S, old = 0.01, S2.STATE_S
        sp = e.data / "state.json"
        sp.unlink(missing_ok=True)
        try:
            task = asyncio.create_task(S2.engine_loop(e, sp, e.data / "RESTART"))
            await asyncio.sleep(0.4)
            task.cancel()
        finally:
            S2.STATE_S = old
        assert sp.exists()

        await o.botx.etail.prime()
        ck = json.loads((o.cfg.data_dir / "bot_tail_engine.json").read_text(encoding="utf-8"))
        assert ck["kinds"] == sorted(o.botx.etail.kinds)
        assert await o.botx.etail.save() >= 0
    finally:
        await o.close()
        await e.close()
