"""LH (02.11): голова для поллеров AnswerUpdated из потока newHeads вместо eth_blockNumber на 4 Гц."""
import time

import config
from services import denim_feed as d
from services import local_head as lh


def _set(head, age):
    with d._state_lock:
        d._state["head"], d._state["t_head"] = head, time.monotonic() - age


def test_fresh_head_used_stale_falls_back(monkeypatch):
    monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD", True, raising=False)
    monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD_MAX_AGE_SEC", 3.0, raising=False)
    old = dict(d._state)
    try:
        _set(123, 0.5)
        assert lh.sealed_head("t") == 123
        _set(123, 5.0)
        assert lh.sealed_head("t") == 0                 # поток молчит → RPC как раньше
        _set(0, 0.0)
        assert lh.sealed_head("t") == 0
        monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD", False, raising=False)
        _set(123, 0.1)
        assert lh.sealed_head("t") == 0                 # откат флагом
    finally:
        with d._state_lock:
            d._state.update(old)


def test_ahead_errors_are_not_node_failures():
    assert lh.is_ahead_error("{'code': -32602, 'message': 'block range extends beyond current head block'}")
    assert lh.is_ahead_error("header not found")
    assert not lh.is_ahead_error("429 Client Error: Too Many Requests")
    assert not lh.is_ahead_error("RPC_BUDGET: daily cap cs#2 (quota limit, 429)")


def test_report_line(monkeypatch, capsys):
    monkeypatch.setattr(config, "ORACLE_LOCAL_HEAD_REPORT_SEC", 0.0, raising=False)
    lh.note("oracle_tx:local")
    assert "[LOCAL_HEAD]" in capsys.readouterr().out
