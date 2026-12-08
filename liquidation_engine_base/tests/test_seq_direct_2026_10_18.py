"""
SEQ (пролив 17.10 21:35) — выстрел в секвенсер из своих потоков, мимо hot loop.

Сеть до секвенсера ~12 мс, а `send` выстрела на разлок 401/870 мс: отправка ждала loop, который
тот же разлок занял реактивным путём. services/seq_sender держит постоянные соединения в своих
потоках; svr_shot.on_unlock шлёт подписанные выстрелы прямо из потока кадра.
"""
import asyncio
import http.server
import json
import threading
import time

import pytest

import config
import core.kill_switch as ks
from services import seq_sender
from workers import sniper_broadcast, svr_shot


class _Seq(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                 # keep-alive, как у секвенсера
    log: list = []
    posts: list = []
    reply: dict = {"jsonrpc": "2.0", "id": 1, "result": "0xabc"}
    conns: set = set()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        _Seq.conns.add(self.client_address)
        items = body if isinstance(body, list) else [body]    # SPD1: пачка JSON-RPC, как у секвенсора
        _Seq.posts.append(len(items))
        outs = []
        for it in items:
            _Seq.log.append((time.perf_counter(), it["method"], it["params"]))
            r = dict(_Seq.reply if it["method"] == "eth_sendRawTransaction" else
                     {"jsonrpc": "2.0", "error": {"code": -32601, "message": "rpc method is not allowed"}})
            r["id"] = it.get("id", 1)
            outs.append(r)
        out = json.dumps(outs if isinstance(body, list) else outs[0]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def seq(monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Seq)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Seq.log, _Seq.conns, _Seq.posts = [], set(), []
    _Seq.reply = {"jsonrpc": "2.0", "id": 1, "result": "0xabc"}
    monkeypatch.setattr(config, "RPC_SEQUENCER_DIRECT", f"http://127.0.0.1:{srv.server_port}/", raising=False)
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD", True, raising=False)
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD_CONNS", 2, raising=False)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    seq_sender._reset_for_tests()
    assert seq_sender.start()
    yield srv
    seq_sender._reset_for_tests()
    srv.shutdown()


def _wait(cond, t=2.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def _sends():
    return [x for x in _Seq.log if x[1] == "eth_sendRawTransaction"]


def test_submit_sends_over_warm_connection(seq, capsys):
    assert _wait(lambda: len(_Seq.log) >= 2)            # оба соединения прогреты на старте
    t = time.perf_counter()
    assert seq_sender.submit(b"\x01\x02", "unlock 0xb1")
    assert _wait(lambda: _sends())
    assert _sends()[0][2] == ["0x0102"]
    assert _sends()[0][0] - t < 0.1
    assert _wait(lambda: "[SEQ_DIRECT] unlock 0xb1" in capsys.readouterr().out)
    assert len(_Seq.conns) == 2                          # без новых TLS на выстрел


def test_same_tx_sent_once(seq):
    assert seq_sender.submit(b"\x05", "a")
    assert not seq_sender.submit(b"\x05", "b")
    assert _wait(lambda: _sends())
    time.sleep(0.05)
    assert len(_sends()) == 1 and seq_sender.stats()["dup"] == 1


def test_already_known_is_counted(seq):
    _Seq.reply = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "already known"}}
    seq_sender.submit(b"\x06", "x")
    assert _wait(lambda: seq_sender.stats()["known"] == 1)


def test_dry_run_and_flag_off_do_not_send(seq, monkeypatch):
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    assert not seq_sender.submit(b"\x07", "dry")
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD", False, raising=False)
    assert not seq_sender.submit(b"\x08", "off")
    time.sleep(0.05)
    assert _sends() == []


def test_reconnects_after_server_drop(seq):
    assert _wait(lambda: len(_Seq.log) >= 2)
    seq.shutdown()
    seq.server_close()
    srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", seq.server_port), _Seq)
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    try:
        seq_sender.submit(b"\x09", "after_drop")
        assert _wait(lambda: _sends(), 3.0)
    finally:
        srv2.shutdown()
        srv2.server_close()


# ── broadcast: «already known» = отправлено ─────────────────────────────────────
class _Resp:
    def __init__(self, j):
        self._j = j

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self._j


class _Sess:
    def __init__(self, j):
        self._j = j

    def post(self, url, data=None, timeout=None):
        return _Resp(self._j)


def test_already_known_in_broadcast_returns_tx_hash(monkeypatch):
    from eth_utils import keccak
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD", True, raising=False)
    s = _Sess({"jsonrpc": "2.0", "id": 1, "error": {"message": "already known"}})
    h = asyncio.run(sniper_broadcast._send_http_aio(s, "http://x", b"\xaa"))
    assert h == "0x" + keccak(b"\xaa").hex()


def test_already_known_flag_off_is_error_as_before(monkeypatch):
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD", False, raising=False)
    s = _Sess({"jsonrpc": "2.0", "id": 1, "error": {"message": "already known"}})
    with pytest.raises(ValueError):
        asyncio.run(sniper_broadcast._send_http_aio(s, "http://x", b"\xaa"))


# ── svr_shot: разлок → секвенсер из потока кадра ────────────────────────────────
def _entry(status="signed"):
    return {"borrower": "0xb1" + "0" * 38, "raw_tx": b"\xde\xad", "status": status, "nonce": 3}


def test_direct_from_unlock_marks_entry(monkeypatch):
    sent = []
    monkeypatch.setattr(seq_sender, "submit", lambda raw, tag="", lane="": sent.append((raw, tag)) or True)
    e = _entry()
    svr_shot._direct(e, "unlock")
    assert sent == [(b"\xde\xad", "unlock 0xb1000000")] and e.get("t_direct")


def test_direct_respects_kill_switch_and_released(monkeypatch):
    sent = []
    monkeypatch.setattr(seq_sender, "submit", lambda raw, tag="", lane="": sent.append(raw) or True)
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", time.time() + 60)
    svr_shot._direct(_entry(), "unlock")
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", 0.0)
    svr_shot._direct(_entry(status="unlocked"), "unlock")   # уже откатан — не слать
    assert sent == []


def test_on_unlock_sends_direct_before_waking_loop(monkeypatch):
    order = []
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", True, raising=False)
    monkeypatch.setattr(svr_shot, "_unlock_enabled", lambda: True)
    monkeypatch.setattr(svr_shot, "_atlas_took", lambda b: False)
    monkeypatch.setattr(svr_shot, "_direct", lambda e, why: order.append(("direct", why)))
    monkeypatch.setattr(svr_shot, "_wake", lambda e: order.append(("wake",)))
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    e = _entry()
    key = ("cbXRP", 900)
    svr_shot._shots[key] = {"asset": "cbXRP", "round": 900, "n_star": 1, "t_star": time.time() + 10,
                            "unlocked": False, "borrowers": [e["borrower"]], "live": [e]}
    try:
        go = svr_shot.on_unlock("cbXRP", 900, "preconf")
    finally:
        svr_shot._shots.pop(key, None)
    assert go == [e]
    assert order == [("direct", "unlock"), ("wake",)]


def test_fire_at_does_not_release_direct_sent_shot(monkeypatch):
    """Выстрел уже в секвенсере (nonce занят) — пауза kill switch не откатывает его nonce,
    fire_at доотправляет рассылкой."""
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", time.time() + 60)
    released, fired = [], []
    monkeypatch.setattr(svr_shot, "_release", lambda e, why: released.append(why) or True)

    async def _fire(raw, *a, **kw):
        fired.append(raw)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro", _fire)
    e = _entry()
    e.update(t_send=time.time() - 0.01, t_direct=time.time(), go=True, t_unlock=time.time(), tx_hash="0x01",
             t_signed=time.time(), key=("cbXRP", 901), est=10.0, hf_round=0.99, tip_wei=10 ** 9,
             gas=500_000, operator=type("Op", (), {"address": "0x" + "1" * 40})(),
             record={"collateral_symbol": "cbXRP", "debt_symbol": "USDC"})
    asyncio.run(svr_shot.fire_at(e))
    assert released == [] and fired == [b"\xde\xad"] and e["status"] == "sent"


def test_spd1_burst_goes_out_in_batches(seq, capsys):
    """SPD1 (30.10): залп разлока из 12 tx — не 12 POST по очереди к 2 соединениям, а пачками."""
    assert _wait(lambda: len(_Seq.log) >= 2)
    n0 = len(_Seq.posts)
    for k in range(12):
        assert seq_sender.submit(bytes([7, k]), f"unlock 0x{k:02x}")
    assert _wait(lambda: len(_sends()) == 12)
    posts = _Seq.posts[n0:]
    assert sum(posts) >= 12 and len([p for p in posts if p > 0]) < 12
    out = capsys.readouterr().out
    assert out.count("res=ok") == 12 and "batch=" in out


def test_spd1_batch_maps_errors_by_id(seq, capsys):
    assert _wait(lambda: len(_Seq.log) >= 2)
    _Seq.reply = {"jsonrpc": "2.0", "error": {"code": -32000, "message": "nonce too low"}}
    for k in range(3):
        seq_sender.submit(bytes([9, k]), "unlock")
    assert _wait(lambda: len(_sends()) == 3)
    time.sleep(0.1)                                     # печать — после ответа
    assert capsys.readouterr().out.count("res=err:nonce too low") == 3


# ── LANE (02.11 17:47 JitoSOL 5596): цепочка nonce одной полосы — через одно соединение, FIFO ─────────

def test_lane_chain_goes_through_one_connection_in_order(seq, monkeypatch):
    """nonce 220 пришёл в секвенсер раньше 219 (разные соединения) → «будущий» → флешблок позже."""
    assert _wait(lambda: len(_Seq.log) >= 2)
    lane = "0x1C137093" + "00" * 16
    for k in range(12):
        assert seq_sender.submit(bytes([11, k]), f"unlock {k}", lane=lane)
    assert _wait(lambda: len(_sends()) == 12)
    order = [bytes.fromhex(x[2][0][2:])[1] for x in _sends()]
    assert order == list(range(12))                     # строго порядок submit = nonce


def test_same_lane_always_same_queue_and_unlaned_takes_shortest(monkeypatch):
    import queue as _queue
    qs = [_queue.Queue() for _ in range(4)]               # без воркеров: только маршрутизация
    monkeypatch.setattr(seq_sender, "_qs", qs)
    q1 = seq_sender._queue_for("0xAbC" + "1" * 37)
    assert q1 is seq_sender._queue_for("0xabc" + "1" * 37)          # регистр адреса не важен
    for q in qs[:-1]:
        q.put(("busy",))
    assert seq_sender._queue_for("") is qs[-1]


def test_sticky_off_uses_shared_queue(monkeypatch):
    monkeypatch.setattr(config, "BROADCAST_SEQ_LANE_STICKY", False, raising=False)
    monkeypatch.setattr(config, "BROADCAST_SEQ_THREAD", True, raising=False)
    monkeypatch.setattr(config, "RPC_SEQUENCER_DIRECT", "http://127.0.0.1:9/", raising=False)
    seq_sender._reset_for_tests()
    assert seq_sender.start()
    assert seq_sender._qs == [] and seq_sender._queue_for("0x" + "2" * 40) is seq_sender._q
    seq_sender._reset_for_tests()
