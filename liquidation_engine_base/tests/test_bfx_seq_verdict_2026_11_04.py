"""BFX (04.11.2026, пролив 03:03): ложный broadcast_fail.

15 tx ушли в секвенсер потоком seq_sender (res=ok за 15–75 мс), а рассылка по узлам в зависшем
event loop отвалилась по таймауту с пустым текстом → [SNIPER] broadcast_fail, хотя все 15 сели
в блок 53486016 (4 взятия не попали в БД). Теперь при отсутствии хэша от узлов спрашиваем исход
прямой отправки той же tx.
"""
import asyncio
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_URLS = ["https://a.rpc", "https://b.rpc"]


async def _timeout_send(session, url, raw_tx):
    raise asyncio.TimeoutError()                     # str(e) == "" — как в 03:03


def _broadcast(raw: bytes):
    from workers.sniper_broadcast import _do_broadcast_aio

    async def _run():
        sessions = {u: MagicMock() for u in _URLS}
        with patch("workers.sniper_broadcast._BROADCAST_URLS_PRIMARY", _URLS), \
             patch("workers.sniper_broadcast._BROADCAST_URLS_FALLBACK", []), \
             patch("workers.sniper_broadcast._aio_http_sessions", sessions), \
             patch("workers.sniper_broadcast._wss_senders", []), \
             patch("workers.sniper_broadcast._SEQ_FIRST_S", 0.0), \
             patch("workers.sniper_broadcast._send_http_aio", side_effect=_timeout_send):
            return await _do_broadcast_aio(raw)
    return asyncio.run(_run())


@pytest.fixture
def seq():
    from services import seq_sender
    seq_sender._reset_for_tests()
    yield seq_sender
    seq_sender._reset_for_tests()


def _put(seq, raw: bytes, res: str) -> str:
    h = seq._tx_hash(raw)
    with seq._sent_lock:
        seq._sent[h] = 0.0
        seq._results[h] = res
    return h


@pytest.mark.parametrize("res", ["ok", "known"])
def test_nodes_timeout_but_sequencer_accepted_is_sent(seq, res):
    raw = b"\x42" * 40
    h = _put(seq, raw, res)
    tx, url, err = _broadcast(raw)
    assert tx == h
    assert url == f"seq_direct({res})"
    assert "TimeoutError" in (err or "")             # ошибки узлов — в partial_fail, с причиной


def test_sequencer_rejected_stays_fail(seq):
    raw = b"\x43" * 40
    _put(seq, raw, "err:nonce too low")
    tx, url, err = _broadcast(raw)
    assert tx is None
    assert err.startswith("seq_direct:err:nonce too low")


def test_not_submitted_to_seq_unchanged(seq):
    tx, url, err = _broadcast(b"\x44" * 40)
    assert tx is None
    assert "seq_direct" not in err
    assert "a.rpc:TimeoutError" in err               # раньше было «a.rpc:» без причины


def test_waits_for_pending_seq_reply(seq):
    raw = b"\x45" * 40
    h = _put(seq, raw, "pending")

    def _later():
        import time
        time.sleep(0.1)
        with seq._sent_lock:
            seq._results[h] = "ok"
    import threading
    threading.Thread(target=_later, daemon=True).start()
    tx, url, _ = _broadcast(raw)
    assert tx == h and url == "seq_direct(ok)"


def test_pending_forever_is_fail_after_wait(seq):
    raw = b"\x46" * 40
    _put(seq, raw, "pending")
    with patch("workers.sniper_broadcast._SEQ_RESULT_WAIT_S", 0.05):
        tx, _, err = _broadcast(raw)
    assert tx is None and "seq_direct:pending" in err


def test_worker_records_result(seq):
    """Поток seq_sender пишет исход в _results по хэшу."""
    import queue
    import threading

    class _FakeConn:
        def __init__(self, url):
            pass

        def post(self, body):
            import json
            j = json.loads(body)
            if isinstance(j, dict) and j.get("method") == "eth_sendRawTransaction":
                return {"jsonrpc": "2.0", "id": 1, "result": "0x1"}, 0.0
            return {"jsonrpc": "2.0", "id": 1, "result": "0x2105"}, 0.0

    q = queue.Queue()
    raw = b"\x47" * 40
    h = seq._tx_hash(raw)
    with seq._sent_lock:
        seq._sent[h] = 0.0
        seq._results[h] = "pending"
    q.put((raw, h, 0.0, "t"))
    with patch.object(seq, "_Conn", _FakeConn):
        threading.Thread(target=seq._worker, args=(0, q), daemon=True).start()
        import time
        for _ in range(100):
            if seq.result(h) != "pending":
                break
            time.sleep(0.01)
    assert seq.result(h) == "ok"
    assert seq.delivered("ok") and seq.delivered("known") and not seq.delivered("err:x")
