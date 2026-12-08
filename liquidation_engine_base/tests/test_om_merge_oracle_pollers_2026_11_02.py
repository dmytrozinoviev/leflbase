"""OM (02.11): один getLogs AnswerUpdated за oracle_logs_loop и ORACLE_TX; ORACLE_TX — фолбэк, если луп молчит."""
import time

import pytest

import config
import workers.oracle_tx_worker as otx


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(config, "ORACLE_MERGE_POLLERS", True, raising=False)
    monkeypatch.setattr(config, "ORACLE_MERGE_STALE_SEC", 5.0, raising=False)
    monkeypatch.setattr(otx, "_merge_addrs", ["0xA", "0xB"])
    monkeypatch.setattr(otx, "_merge_state", {"t": 0.0, "to": 0, "delivered": 0, "dropped": 0})
    while not otx._merge_q.empty():
        otx._merge_q.get_nowait()
    yield
    while not otx._merge_q.empty():
        otx._merge_q.get_nowait()


def test_not_live_until_first_delivery_then_stale():
    assert not otx._merged_live()                    # луп ещё не отдавал — ORACLE_TX опрашивает сам
    otx.deliver([], 100)                             # пустой ответ — тоже признак жизни
    assert otx._merged_live()
    otx._merge_state["t"] = time.monotonic() - 6.0
    assert not otx._merged_live()                    # луп молчит > 5 с → свой опрос


def test_deliver_queues_logs_and_tracks_head():
    otx.deliver([{"address": "0xA"}, {"address": "0xB"}], 105)
    otx.deliver([], 103)
    assert otx._merge_q.qsize() == 2
    assert otx._merge_state["to"] == 105             # не откатывается назад


def test_disabled_flag(monkeypatch):
    monkeypatch.setattr(config, "ORACLE_MERGE_POLLERS", False, raising=False)
    assert otx.merged_addresses() == []
    otx.deliver([{"address": "0xA"}], 1)
    assert otx._merge_q.qsize() == 0 and not otx._merged_live()


def test_no_addresses_no_merge(monkeypatch):
    monkeypatch.setattr(otx, "_merge_addrs", [])
    otx.deliver([{"address": "0xA"}], 1)
    assert not otx._merged_live() and otx.merged_addresses() == []


def test_oracle_logs_loop_wires_merge():
    import inspect
    import workers.sniper_oracle as so
    src = inspect.getsource(so.oracle_logs_loop)
    assert "merged_addresses()" in src and "_otx_merge.deliver(logs, safe_to)" in src


def test_svr_apply_skips_scan_without_new_block():
    import inspect
    import workers.svr_apply_scheduler as sas
    src = inspect.getsource(sas.svr_apply_scheduler)
    # голова из потока решает только «скан нужен?», голова для getLogs — у того же узла (w3.eth.block_number)
    assert '_local_head.sealed_head("svr_apply")' in src
    assert "_lh <= last_scan_block" in src and "head = w3.eth.block_number" in src
