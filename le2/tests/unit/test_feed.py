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


class Logs:
    def __init__(self):
        self.nodes = []
        self.result: list = []
        self.status = OK
        self.calls: list = []

    async def call(self, method, params):
        self.calls.append(params[0])
        return Res(self.status, list(self.result) if self.status == OK else None)


def lg(block, idx, tx="0x01"):
    return {"address": A, "blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": tx, "topics": []}


def head(n, src="a", ms=None):
    return Head(n, "0x", 0, ms or 0, 10**7, exact=ms is not None, src=src, t_recv=0.0)


def feed(read_n=None, limits=None):
    lp = Logs()
    f = Feed(chain_id=8453, ws_heads=[], ws_logs=[], read=Read(read_n), logs=lp, clock=clock_now(),
             logs_limits=limits or {}, reconcile_blocks=5, max_head_jump=300)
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
    await f.reconcile(110)
    assert f.stats["http_short"] == 1 and f._cursor == 99
    lp.result = [lg(101, 0), lg(104, 2, "0x02")]             # полный ответ: новый лог дочитан, курсор сдвинут
    got = []
    f.on_log(got.append)
    await f.reconcile(110)
    assert f._cursor == 109 and f.stats["logs_http"] == 1 and len(got) == 1


async def test_reconcile_failure_holds_cursor_and_respects_limits():
    f, lp = feed(limits={})
    f.max_blocks, f.max_addrs = 10, 1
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
