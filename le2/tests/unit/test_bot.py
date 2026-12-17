"""Бот 17.12: оформление, тревоги, деньги по квитанциям, тень, и смоук — каждый экран рисуется на заполненном
наблюдателе и снимке движка, каждая кнопка ведёт на существующую команду."""
from __future__ import annotations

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
