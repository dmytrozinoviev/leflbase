"""HJ (13.11): Tenderly WS отдал заголовки чужой цепи (№ 65 558 468 при голове Base 56 859 0xx) —
ложная голова застыла «свежей», поллеры AnswerUpdated молчали 40+ мин."""
import time

import config
from services import denim_feed as d
from services import local_head as lh

REAL = 56_859_026
BOGUS = 65_558_468


def _hdr(n):
    return {"number": hex(n), "timestamp": hex(1_763_000_000)}


def _reset(head=0, age=0.0):
    with d._state_lock:
        d._state.update(head=head, head_ts=0, t_head=(time.monotonic() - age) if head else 0.0)
    d._hj_last_warn[0] = 0.0


def _run(monkeypatch, fn):
    monkeypatch.setattr(d, "_maybe_activate", lambda h: None)
    monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD", True, raising=False)
    monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD_MAX_AGE_SEC", 3.0, raising=False)
    old = dict(d._state)
    try:
        fn()
    finally:
        with d._state_lock:
            d._state.clear()
            d._state.update(old)


def test_bogus_jump_rejected_head_stays_real(monkeypatch, capsys):
    def body():
        _reset(REAL, 0.2)
        assert d._on_head(_hdr(BOGUS), time.time(), None) == 0
        assert d._state["head"] == REAL
        assert "HJ: заголовок №65558468 отброшен" in capsys.readouterr().out
        assert d._on_head(_hdr(REAL + 1), time.time(), None) == REAL + 1
        assert lh.sealed_head("t") == REAL + 1
    _run(monkeypatch, body)


def test_legit_gap_after_outage_accepted(monkeypatch):
    def body():
        _reset(REAL, 120.0)                       # 2 мин без заголовков → +600 блоков Base — правда
        assert d._on_head(_hdr(REAL + 600), time.time(), None) == REAL + 600
        assert d._state["head"] == REAL + 600
    _run(monkeypatch, body)


def test_stuck_head_goes_stale_then_resets(monkeypatch, capsys):
    """Ложная голова уже внутри (первый заголовок после рестарта): реальные заголовки ниже не освежают
    t_head → sealed_head = 0 (поллеры на RPC); через DENIM_HEAD_RESET_SEC — сброс на реальную."""
    monkeypatch.setattr(config, "DENIM_HEAD_RESET_SEC", 10.0, raising=False)

    def body():
        _reset(BOGUS, 4.0)
        d._on_head(_hdr(REAL), time.time(), None)
        assert d._state["head"] == BOGUS
        assert lh.sealed_head("t") == 0           # стала несвежей — не «свежая ложь»
        _reset(BOGUS, 11.0)
        assert d._on_head(_hdr(REAL + 1), time.time(), None) == REAL + 1
        assert d._state["head"] == REAL + 1
        assert lh.sealed_head("t") == REAL + 1
        assert "сброс на 56859027" in capsys.readouterr().out
    _run(monkeypatch, body)


def test_first_head_and_normal_progress(monkeypatch):
    def body():
        _reset(0)
        assert d._on_head(_hdr(REAL), time.time(), None) == REAL
        assert d._on_head(_hdr(REAL + 1), time.time(), None) == REAL + 1
        assert d._on_head(_hdr(REAL), time.time(), None) == REAL      # повтор ниже — не сброс, голова та же
        assert d._state["head"] == REAL + 1
    _run(monkeypatch, body)


# ── HJ2: eth_chainId на подключении WS ────────────────────────────────────────
import asyncio
import json

import pytest

from services import ws_chain
from tests.test_denim_feed_2026_10_31 import _FakeWS


class _RawWS(_FakeWS):
    """Без автоответа на eth_chainId — сценарий задаёт ответ сам."""
    def send(self, s):
        self.sent.append(json.loads(s))


def test_sync_wrong_chain_raises_before_subscribe():
    ws = _RawWS([json.dumps({"id": ws_chain._REQ_ID, "result": hex(10)})])
    c = d._Conn(ws, ("0x1",), None, None)
    with pytest.raises(RuntimeError, match="чужая цепь"):
        c.subscribe()
    assert [m["method"] for m in ws.sent] == ["eth_chainId"]     # до eth_subscribe не дошли


def test_sync_base_ok_keeps_early_messages():
    early = []
    note = json.dumps({"method": "eth_subscription", "params": {}})
    ws = _RawWS([note, json.dumps({"id": ws_chain._REQ_ID, "result": "0x2105"})])
    ws_chain.check_sync(ws, early)
    assert len(early) == 1


def test_sync_error_reply_raises():
    ws = _RawWS([json.dumps({"id": ws_chain._REQ_ID, "error": {"code": 15, "message": "rate limit"}})])
    with pytest.raises(RuntimeError, match="eth_chainId error"):
        ws_chain.check_sync(ws, [])


def test_async_check():
    class _A:
        def __init__(self, replies):
            self.r = list(replies)

        async def send(self, s):
            pass

        async def recv(self):
            return self.r.pop(0)

    asyncio.run(ws_chain.check_async(_A([json.dumps({"id": ws_chain._REQ_ID, "result": "0x2105"})])))
    with pytest.raises(RuntimeError, match="8453"):
        asyncio.run(ws_chain.check_async(_A([json.dumps({"id": ws_chain._REQ_ID, "result": "0x1"})])))


def test_flag_off(monkeypatch):
    monkeypatch.setattr(config, "WS_CHAIN_ID_CHECK", False, raising=False)
    ws = _RawWS([json.dumps({"id": 1, "result": "0xH"}), json.dumps({"id": 2, "result": "0xL"})])
    d._Conn(ws, ("0x1",), None, None).subscribe()
    assert ws.sent[0]["method"] == "eth_subscribe"
