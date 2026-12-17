"""Поток событий: дедуп голов, скачок без сверки, полнота дочитки логов (уроки 20–22)."""
from chain.feed import Feed, Head
from chain.rpc import FAIL, OK, Res
from tests.unit.fakes import clock_now

A = "0x" + "aa" * 20


class Read:
    def __init__(self, n):
        self.n = n

    async def block_number(self):
        return Res(OK, self.n) if self.n is not None else Res(FAIL, error="x")


class N:
    def __init__(self, h):
        self.host, self.url, self.fail_until = h, "https://" + h, 0.0


class Logs:
    """Пул логов: узлы по порядку; status — общий исход, bad — хосты, что отвечают FAIL."""
    def __init__(self, hosts=("n",)):
        self.nodes = [N(h) for h in hosts]
        self.result: list = []
        self.status = OK
        self.bad: set = set()
        self.calls: list = []
        self.by: list = []

    def order(self):
        return list(self.nodes)

    async def call(self, method, params, timeout=None, nodes=None):
        n = (nodes or self.nodes)[0]
        self.calls.append(params[0])
        self.by.append(n.host)
        if self.status != OK or n.host in self.bad:
            return Res(FAIL, None, error="x")
        a, b = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
        ad = set(params[0]["address"])
        return Res(OK, [x for x in self.result if a <= int(x["blockNumber"], 16) <= b and x["address"] in ad])


def lg(block, idx, tx="0x01"):
    return {"address": A, "blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": tx, "topics": []}


def head(n, src="a", ms=None):
    return Head(n, "0x", 0, ms or 0, 10**7, exact=ms is not None, src=src, t_recv=0.0)


def feed(read_n=None, limits=None, hosts=("n",), **kw):
    lp = Logs(hosts)
    f = Feed(chain_id=8453, ws_heads=[], ws_logs=[], read=Read(read_n), logs=lp, clock=clock_now(),
             logs_limits=limits or {}, reconcile_blocks=5, max_head_jump=300, **kw)
    return f, lp


async def test_heads_dedup_and_gap():
    f, _ = feed()
    seen = []
    f.on_head(lambda h: seen.append(h.n))
    assert await f.accept_head(head(100))
    assert not await f.accept_head(head(100, "b"))          # второй источник — дубль
    assert not await f.accept_head(head(99))
    assert await f.accept_head(head(103))
    assert seen == [100, 103] and f.stats["dup"] == 2 and f.stats["gap"] == 2
    assert f.stats["first"] == {"a": 2}


async def test_head_jump_needs_http_confirmation():
    f, _ = feed(read_n=150)
    await f.accept_head(head(100))
    assert not await f.accept_head(head(100 + 301))          # HTTP говорит 150 — чужая цепь / битый узел
    assert f.stats["bad_jump"] == 1 and f.head.n == 100
    f.read.n = 401
    assert await f.accept_head(head(401))


async def test_consumer_error_does_not_kill_feed():
    f, _ = feed()
    f.on_head(lambda h: 1 / 0)
    assert await f.accept_head(head(5))


async def test_reconcile_detects_short_http_and_holds_cursor():
    f, lp = feed()
    f.set_addresses([A])
    f._cursor = 99
    assert f._accept_log(lg(101, 0), "ws")                   # по WS пришёл лог блока 101
    lp.result = []                                           # «успешный» пустой ответ HTTP
    await f.reconcile(111)
    assert f.stats["http_short"] == 1 and f._cursor == 99
    lp.result = [lg(101, 0), lg(104, 2, "0x02")]             # полный ответ: новый лог дочитан, курсор сдвинут
    got = []
    f.on_log(got.append)
    await f.reconcile(111)
    assert f._cursor == 109 and f.stats["logs_http"] == 1 and len(got) == 1


async def test_reconcile_failure_holds_cursor_and_respects_limits():
    f, lp = feed(limits={"n": (10, 1)})
    f.set_addresses([A, "0x" + "bb" * 20])
    f._cursor = 99
    await f.reconcile(125)                                   # 100..124 = 3 куска блоков × 2 куска адресов
    assert len(lp.calls) == 6 and all(len(c["address"]) == 1 for c in lp.calls)
    assert all(int(c["toBlock"], 16) - int(c["fromBlock"], 16) < 10 for c in lp.calls)
    lp.status = FAIL
    f._cursor = 99
    await f.reconcile(140)
    assert f._cursor == 99 and f.stats["reconcile_fail"] == 1


async def test_removed_and_foreign_logs_ignored():
    f, _ = feed()
    f.set_addresses([A])
    assert not f._accept_log({**lg(1, 0), "removed": True}, "ws")
    assert not f._accept_log({**lg(1, 1), "address": "0x" + "cc" * 20}, "ws")
    assert f._accept_log(lg(1, 2), "ws") and not f._accept_log(lg(1, 2), "http")


async def test_ws_drop_is_logged_not_fatal():
    """G17 (15.12): обрыв WS писался полем kind= и падал TypeError в Engine.j(kind, **f) → exit(3) всего движка."""
    import asyncio
    logged = []

    def j(kind, **fields):                       # подпись как у Engine.j
        logged.append((kind, fields))

    f, _ = feed()
    f._log = j
    calls = 0

    async def drop(*a, **kw):
        nonlocal calls
        calls += 1
        raise ConnectionError("closed")

    f._ws_session = drop
    t = asyncio.create_task(f._ws_loop("wss://node.example/x", "heads"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if logged:
            break
    assert not t.done(), t.exception() if t.done() else None
    t.cancel()
    assert logged and logged[0][0] == "feed_ws_error" and logged[0][1]["stream"] == "heads"


def test_journal_accepts_kind_field(tmp_path):
    """G17: поле kind= в записи журнала — законно (kind у write только позиционный)."""
    from ops.journal import Journal
    rec = Journal(tmp_path).write("feed_ws_error", kind="heads")
    assert rec["k"] == "feed_ws_error" and rec["kind"] == "heads"


B = "0x" + "bb" * 20
MANY = ["0x" + f"{i:040x}" for i in range(1, 26)]


async def test_logs_chunked_per_node_widest_first():
    """17.12: 25 адресов — одним запросом в узел без потолка адресов, а не 3 кусками по минимуму пула (publicnode 10)."""
    f, lp = feed(limits={"pn": (5000, 10), "wide": (1000, 1000)}, hosts=("pn", "wide"))
    assert f.max_blocks == 1000 and f.max_addrs == 1000
    f.set_addresses(MANY)
    f._cursor = 99
    await f.reconcile(106)                                    # голова 106 → до 104 (HEAD_MARGIN 2)
    assert lp.by == ["wide"] and len(lp.calls[0]["address"]) == 25 and f._cursor == 104


async def test_logs_failed_parts_go_to_next_node_under_its_caps():
    f, lp = feed(limits={"pn": (5000, 10), "wide": (1000, 1000)}, hosts=("pn", "wide"))
    f.set_addresses(MANY)
    lp.result = [{**lg(102, 0), "address": MANY[20]}]
    lp.bad = {"wide"}
    got = []
    f.on_log(got.append)
    f._cursor = 99
    await f.reconcile(106)
    assert lp.by == ["wide", "pn", "pn", "pn"] and all(len(c["address"]) <= 10 for c in lp.calls[1:])
    assert f._cursor == 104 and len(got) == 1
    lp.bad = {"wide", "pn"}                                   # никто не сдал — курсор стоит
    await f.reconcile(110)
    assert f._cursor == 104 and f.stats["reconcile_fail"] == 1


async def test_logs_unhealthy_node_goes_last_and_block_caps_split():
    import time as _t
    f, lp = feed(limits={"narrow": (10, 1000), "wide": (1000, 1000)}, hosts=("narrow", "wide"))
    f.set_addresses([A])
    lp.nodes[1].fail_until = _t.monotonic() + 60               # wide на карантине
    f._cursor = 99
    await f.reconcile(127)                                    # 100..125 = 26 блоков → 3 куска у narrow
    assert lp.by == ["narrow"] * 3 and f._cursor == 125


async def test_backfill_splits_per_node_and_keeps_order():
    f, lp = feed(limits={"narrow": (10, 1000)}, hosts=("narrow",))
    f.set_addresses([A])
    lp.result = [lg(100 + i, 0, tx=f"0x{i:02x}") for i in range(0, 40, 3)]
    got = []
    f.on_log(lambda x: got.append(int(x["blockNumber"], 16)))
    assert await f.backfill(100, 139) == 139
    assert got == sorted(got) and len(got) == len(lp.result) and all(
        int(c["toBlock"], 16) - int(c["fromBlock"], 16) < 10 for c in lp.calls)


async def test_ws_reject_pauses_instead_of_hammering():
    """17.12: Tenderly WS 429 — 631 отказ за 53 мин при повторе раз в 10 с. Отказ узла — пауза ws_pause_s."""
    import asyncio
    import aiohttp
    from unittest.mock import MagicMock
    f, _ = feed(ws_pause_s=30.0)
    calls = 0

    async def reject(*a, **kw):
        nonlocal calls
        calls += 1
        raise aiohttp.WSServerHandshakeError(MagicMock(real_url="wss://x"), (), status=429, message="Invalid")

    f._ws_session = reject
    t = asyncio.create_task(f._ws_loop("wss://node.example/x", "heads"))
    await asyncio.sleep(0.2)
    assert calls == 1 and f.stats["ws_pause"] == 1           # спит ws_pause_s (30 с), а не backoff
    t.cancel()

    async def sub_reject(*a, **kw):
        nonlocal calls
        calls += 1
        return True                                          # отказ подписки (preconf -32611)

    f._ws_session = sub_reject
    calls = 0
    t = asyncio.create_task(f._ws_loop("wss://node.example/x", "heads"))
    await asyncio.sleep(0.2)
    assert calls == 1 and f.stats["ws_pause"] == 2
    t.cancel()


async def test_http_heads_when_ws_silent_and_reconcile_on_crossing():
    import asyncio

    class R(Read):
        def __init__(self):
            super().__init__(None)
            self.k = 0

        async def get_block(self, tag="latest", full=False):
            self.k += 1
            n = 100 + 3 * self.k                              # опрос раз в 3 блока — кратные 5 пропускаются
            return Res(OK, {"number": hex(n), "hash": "0x", "timestamp": hex(1)}, node="h")

    lp = Logs()
    f = Feed(chain_id=8453, ws_heads=[], ws_logs=[], read=R(), logs=lp, clock=clock_now(), logs_limits={},
             reconcile_blocks=5, http_heads_s=0.02)
    f.set_addresses([A])
    f._cursor = 100
    t = asyncio.create_task(f._http_heads_loop())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if f.head and f.head.n >= 112:
            break
    t.cancel()
    await asyncio.sleep(0.01)
    assert f.stats["http_heads"] >= 4 and f.head.src == "http:h"
    assert lp.calls and f._cursor >= 105                     # 103→106 пересёк 105 — дочитка пошла


def test_merge_glues_failed_parts_back():
    from chain.feed import _merge
    a10, b10 = MANY[:10], MANY[10:20]
    parts = [(0, 999, a10), (0, 999, b10), (1000, 1999, a10), (1000, 1999, b10), (3000, 3999, a10)]
    got = sorted(_merge(parts), key=lambda x: (x[0], len(x[2])))
    assert [(a, b, len(ad)) for a, b, ad in got] == [(0, 1999, 20), (3000, 3999, 10)]


async def test_rate_limited_node_drops_rest_of_its_parts():
    """Ревью 17.12 п.4а: узел ответил 429 — остаток его кусков не шлётся ему, а идёт следующему (склеенным)."""
    from chain import rpc as rpcmod
    f, lp = feed(limits={"t": (10, 1000), "w": (5, 1000)}, hosts=("t", "w"))   # t — 10 кусков, w — 20: t первым
    f.set_addresses([A])
    real = lp.call

    async def call(method, params, timeout=None, nodes=None):
        n = (nodes or lp.nodes)[0]
        if n.host == "t":
            rpcmod._RATE_UNTIL[n.url] = 1e18                # первый же ответ — 429 (карантин пула)
            lp.by.append("t")
            return Res(FAIL, None, error="HTTP 429")
        return await real(method, params, timeout, nodes)
    lp.call = call
    try:
        res = await f._get_logs(100, 199, [A])
    finally:
        rpcmod._RATE_UNTIL.pop("https://t", None)
    assert res is not None and lp.by[0] == "t" and lp.by.count("t") == 1      # остальные 9 кусков t не ушли
    assert lp.by[1:] == ["w"] * 20 and lp.nodes[0].fail_until > 0              # склеены и порезаны под w


async def test_ws_pause_grows_and_empty_session_is_reject(monkeypatch):
    import asyncio
    import chain.feed as fm
    f, _ = feed(ws_pause_s=300.0)
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(d):
        sleeps.append(d)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError
        await real_sleep(0)
    monkeypatch.setattr(fm.asyncio, "sleep", fake_sleep)

    async def empty(*a, **kw):                               # закрыл, ничего не отдав → _ws_session вернул True
        return True
    f._ws_session = empty
    try:
        await f._ws_loop("wss://n/x", "heads")
    except asyncio.CancelledError:
        pass
    assert sleeps == [10.0, 60.0, 300.0, 300.0] and f.stats["ws_pause"] == 4


async def test_all_nodes_quarantined_before_pass_are_still_tried():
    """Ревью 17.12 (2-й проход): карантин с прошлых проходов не запрещает попытку — «сбойны все — пробуем все»."""
    from chain import rpc as rpcmod
    f, lp = feed(limits={"a": (1000, 1000), "b": (1000, 1000)}, hosts=("a", "b"))
    f.set_addresses([A])
    lp.result = [lg(101, 0)]
    for n in lp.nodes:
        n.fail_until = 1e18
    rpcmod._RATE_UNTIL["https://a"] = 1e18
    try:
        f._cursor = 99
        await f.reconcile(106)
    finally:
        rpcmod._RATE_UNTIL.pop("https://a", None)
    assert lp.by and f._cursor == 104 and f.stats["logs_http"] == 1


async def test_ws_chain_id_error_is_reject_not_foreign_chain():
    """17.12: drpc WS ответил ошибкой на eth_chainId (лимит) — 42 ложных feed_bad_chain. Ошибка — отказ узла."""
    import json as _j
    from unittest.mock import patch
    import aiohttp
    logged = []
    f, _ = feed()
    f._log = lambda k, **kw: logged.append(k)

    class Msg:
        def __init__(self, d):
            self.type, self.data = aiohttp.WSMsgType.TEXT, _j.dumps(d)

    class WS:
        async def send_json(self, x):
            pass

        def __aiter__(self):
            async def gen():
                yield Msg({"id": 1, "error": {"code": -32005, "message": "rate limit"}})
            return gen()

    class Ctx:
        async def __aenter__(self):
            return WS()

        async def __aexit__(self, *a):
            return False

    class Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, *a, **kw):
            return Ctx()

    with patch("chain.feed.aiohttp.ClientSession", Sess):
        assert await f._ws_session("wss://n/x", ["newHeads"], lambda h: None) is True
    assert logged == ["feed_sub_error"] and f.stats["bad_chain"] == 0


async def test_removed_log_unblocks_cursor_and_phantom_is_dropped():
    """Ревью 17.12: лог из WS, которого нет в цепи (реорг — removed; ложный узел — фантом), не держит курсор вечно."""
    f, lp = feed()
    f.set_addresses([A])
    f._cursor = 99
    assert f._accept_log(lg(101, 0), "ws", "bad.node")
    f._accept_log({**lg(101, 0), "removed": True}, "ws", "bad.node")   # реорг — снят
    await f.reconcile(106)
    assert f._cursor == 104 and f.stats["http_short"] == 0
    seen = []
    f._log = lambda k, **kw: seen.append((k, kw))
    assert f._accept_log(lg(106, 1, tx="0x99"), "ws", "bad.node")      # фантом: HTTP его не вернёт никогда
    for h in (111, 116):
        await f.reconcile(h)
        assert f._cursor == 104                                         # две недостачи — курсор стоит
    await f.reconcile(121)                                              # третья — фантом снят, курсор пошёл
    assert f._cursor == 119 and f.stats["ws_phantom"] == 1
    assert ("feed_ws_phantom", {"src": "bad.node", "block": 106, "tx": "0x99", "idx": 1}) in seen


async def test_phantom_and_removed_notify_consumers():
    f, _ = feed()
    f.set_addresses([A])
    gaps = []
    f.on_gap(lambda a, b: gaps.append((a, b)))
    f._accept_log(lg(101, 0), "ws", "n")
    f._accept_log({**lg(101, 0), "removed": True}, "ws", "n")
    f._accept_log({**lg(102, 0), "removed": True}, "ws", "n")      # не видели — нечего перечитывать
    f._cursor = 99
    f._accept_log(lg(103, 1, tx="0x77"), "ws", "n")
    for h in (106, 111, 116):
        await f.reconcile(h)
    assert gaps == [(101, 101), (103, 103)]
