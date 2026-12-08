"""LV (15.10): сторож живости Morpho-снайпера — A: вход в гейт висит; B: пробуждение без прохода отбора кандидатов."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

import config
import services.sniper_liveness as lv
import workers.morpho_gate as mg


@pytest.fixture(autouse=True)
def _clean():
    with lv._lock:
        lv._inflight.clear()
    lv._last_wake = lv._last_pass = 0.0
    yield
    with lv._lock:
        lv._inflight.clear()
    lv._last_wake = lv._last_pass = 0.0


def test_quiet_is_alive():
    assert lv.check() == []


def test_gate_stuck_detected_and_cleared():
    i = lv.gate_enter("0xdeadbeef")
    now = time.monotonic()
    assert lv.check(now + 30) == []
    hits = lv.check(now + 61)
    assert [h[0] for h in hits] == ["gate_stuck"] and "0xdeadbeef" in hits[0][2]
    lv.gate_exit(i)
    assert lv.check(now + 61) == []


def test_wake_without_pass_detected_pass_clears():
    lv.note_wake()
    now = time.monotonic()
    assert [h[0] for h in lv.check(now + 61)] == ["wake_unserved"]
    lv.note_pass()
    assert lv.check(now + 61) == []


def test_real_gate_wrapper_tracks_hanging_call():
    """Сценарий 15.10: корутина гейта ждёт вечно — сторож видит вход, выход снимает учёт."""
    gate = asyncio.Event()

    async def _hang(*a, **k):
        await gate.wait()
        return False

    async def run():
        with patch.object(mg, "_try_execute_morpho_impl", _hang):
            t = asyncio.create_task(mg.try_execute_morpho(None, "0xabc0000000", None, "WETH", "USDC"))
            await asyncio.sleep(0.01)
            assert len(lv._inflight) == 1
            hits = lv.check(time.monotonic() + 61)
            gate.set()
            await t
            return hits
    hits = asyncio.run(run())
    assert hits and hits[0][0] == "gate_stuck"
    assert lv._inflight == {}


class _Ticks:
    def __init__(self, n):
        self.n = n

    def wait(self, _t=None):
        self.n -= 1
        return self.n < 0


class _Exit(Exception):
    pass


def _run_watchdog(ticks, exit_on_wake=False, grace=0.0):
    sent = []
    import core.kill_switch as ks
    import tg.notifier as tgn

    def _boom(code):
        raise _Exit(code)
    with patch.object(ks, "KILL_EVENT", _Ticks(ticks)), \
         patch.object(config, "MORPHO_LIVENESS_GATE_STUCK_SEC", 0.0, create=True), \
         patch.object(config, "MORPHO_LIVENESS_WAKE_SEC", 0.0, create=True), \
         patch.object(config, "MORPHO_LIVENESS_EXIT_SEC", 0.0001, create=True), \
         patch.object(config, "MORPHO_LIVENESS_EXIT_ON_WAKE", exit_on_wake, create=True), \
         patch.object(config, "MORPHO_LIVENESS_GRACE_SEC", grace, create=True), \
         patch.object(tgn, "send_direct", lambda t, *a, **k: sent.append(t)), \
         patch("os._exit", _boom), patch.object(lv.time, "sleep", lambda s: None):
        try:
            lv.watchdog()
            return sent, None
        except _Exit as e:
            return sent, e.args[0]


def test_watchdog_exits_on_gate_stuck():
    lv.gate_enter("0x1")
    time.sleep(0.01)
    sent, code = _run_watchdog(ticks=3)
    assert code == 1 and any("SNIPER LIVENESS" in t for t in sent)


def test_watchdog_wake_unserved_alert_only_by_default(capsys):
    lv.note_wake()
    time.sleep(0.01)
    sent, code = _run_watchdog(ticks=3)
    assert code is None
    assert sum("SNIPER LIVENESS" in t for t in sent) == 1          # один алерт, без спама
    assert "[SNIPER_LIVENESS] 🔴 wake_unserved" in capsys.readouterr().out


def test_watchdog_wake_unserved_exits_when_enabled():
    lv.note_wake()
    time.sleep(0.01)
    _, code = _run_watchdog(ticks=3, exit_on_wake=True)
    assert code == 1


def test_watchdog_grace_after_start_does_not_judge():
    lv.gate_enter("0x1")
    sent, code = _run_watchdog(ticks=3, grace=3600.0)
    assert code is None and sent == []


def test_wake_and_pass_hooks_are_wired():
    import inspect
    import workers.sniper_loop as sl
    import workers.svr_apply_scheduler as sas
    assert "_lv_note_pass()" in inspect.getsource(sl._morpho_candidates_for_asset)
    assert "note_wake()" in inspect.getsource(sas._wake_morpho)
