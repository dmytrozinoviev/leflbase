"""TP (15.10): у выстрела по transmit есть боевые цели — пробуждение реактивного пути по активу откладывается
(подготовка выстрела без конкуренции за GIL); без целей — сразу, как было."""

import time

import config
import services.flashblocks_feed as fb
from workers import svr_shot

_AGG = "0x" + "cd" * 20


def _log(rnd):
    return {"address": _AGG, "topics": [fb._T_ANSWER_UPDATED, hex(270_000_000_000), hex(rnd)],
            "blockNumber": hex(52531717), "transactionHash": "0x" + "aa" * 32}


def _wire(monkeypatch, borrowers):
    order = []
    monkeypatch.setattr(svr_shot, "enabled", lambda: False)
    monkeypatch.setattr(svr_shot, "transmit_enabled", lambda: True)
    monkeypatch.setattr(svr_shot, "on_transmit",
                        lambda *a: order.append(("shot", time.perf_counter())) or {"borrowers": list(borrowers)})
    monkeypatch.setattr(fb, "notify_oracle_event", lambda a: order.append(("wake", time.perf_counter())))
    with fb._seen_lock:
        fb._seen.clear()
    return order


def test_no_targets_wakes_immediately(monkeypatch):
    order = _wire(monkeypatch, [])
    fb._handle_answer_updated(_log(601), {_AGG: "cbETH"})
    assert [k for k, _ in order] == ["shot", "wake"]


def test_targets_delay_reactive_wake(monkeypatch):
    monkeypatch.setattr(config, "SVR_TRANSMIT_REACTIVE_DELAY_MS", 30.0, raising=False)
    order = _wire(monkeypatch, ["0xcb1"])
    fb._handle_answer_updated(_log(602), {_AGG: "cbETH"})
    assert [k for k, _ in order] == ["shot"]                    # пробуждения ещё нет
    time.sleep(0.08)
    assert [k for k, _ in order] == ["shot", "wake"]
    assert order[1][1] - order[0][1] >= 0.025
    assert fb.get_feed_stats().get("transmit_reactive_delayed", 0) >= 1


def test_delay_zero_is_old_behaviour(monkeypatch):
    monkeypatch.setattr(config, "SVR_TRANSMIT_REACTIVE_DELAY_MS", 0.0, raising=False)
    order = _wire(monkeypatch, ["0xcb1"])
    fb._handle_answer_updated(_log(603), {_AGG: "cbETH"})
    assert [k for k, _ in order] == ["shot", "wake"]


def test_shadow_round_gets_tp_delay(monkeypatch):
    monkeypatch.setattr(config, "SVR_TRANSMIT_REACTIVE_DELAY_MS", 30.0, raising=False)
    order = []
    monkeypatch.setattr(svr_shot, "enabled", lambda: False)
    monkeypatch.setattr(svr_shot, "transmit_enabled", lambda: True)
    monkeypatch.setattr(svr_shot, "on_transmit",
                        lambda *a: order.append(("shot", time.perf_counter())) or {"borrowers": [], "tp_ms": 30.0})
    monkeypatch.setattr(fb, "notify_oracle_event", lambda a: order.append(("wake", time.perf_counter())))
    with fb._seen_lock:
        fb._seen.clear()
    fb._handle_answer_updated(_log(604), {_AGG: "cbETH"})
    assert [k for k, _ in order] == ["shot"]
    time.sleep(0.08)
    assert [k for k, _ in order] == ["shot", "wake"] and order[1][1] - order[0][1] >= 0.025
