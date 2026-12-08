"""SNH (13.11): SVR newHeads — из потока Denim, свой WS только для SecondaryRound."""
import threading
import time

import config
from services import denim_feed as d
from workers import svr_apply_scheduler as svr

BASE = 56_900_000


def _hdr(n):
    return {"number": hex(n), "timestamp": hex(1_763_000_000)}


def _with_state(monkeypatch, fn):
    monkeypatch.setattr(d, "_maybe_activate", lambda h: None)
    old, old_l = dict(d._state), list(d._head_listeners)
    try:
        with d._state_lock:
            d._state.update(head=0, t_head=0.0)
        fn()
    finally:
        with d._state_lock:
            d._state.clear()
            d._state.update(old)
        d._head_listeners[:] = old_l


def test_listener_only_on_new_head(monkeypatch):
    got = []

    def body():
        d.add_head_listener(got.append)
        d.add_head_listener(got.append)                       # повторная регистрация — без дублей
        d._on_head(_hdr(BASE), time.time(), None)
        d._on_head(_hdr(BASE), time.time(), None)             # повтор — не новая голова
        d._on_head(_hdr(BASE + 1), time.time(), None)
        d._on_head(_hdr(BASE + 9_000_000), time.time(), None)  # HJ-отброс — слушателю не идёт
        assert got == [BASE, BASE + 1]
    _with_state(monkeypatch, body)


def test_listener_error_does_not_break_head(monkeypatch):
    def body():
        d.add_head_listener(lambda n: 1 / 0)
        assert d._on_head(_hdr(BASE), time.time(), None) == BASE
        assert d._state["head"] == BASE
    _with_state(monkeypatch, body)


def test_svr_takes_heads_from_denim_without_ws(monkeypatch, capsys):
    """agg пуст → WS не открывается вовсе; головы Denim доходят до _nh_due по порядку."""
    kill = threading.Event()
    seen = []
    monkeypatch.setattr(svr, "KILL_EVENT", kill)
    monkeypatch.setattr(config, "SVR_NH_FROM_DENIM", True, raising=False)
    monkeypatch.setattr(svr, "_make_w3", lambda u: object())
    monkeypatch.setattr(svr, "_svr_http_urls", lambda: ["http://x"])
    monkeypatch.setattr(svr, "_by_feed", lambda: True)
    monkeypatch.setattr(svr, "_note_confirm_head", lambda n: None)
    monkeypatch.setattr(svr, "_nh_due", lambda pending, at, now, n: seen.append(n) or [])

    def body():
        t = threading.Thread(target=svr._newheads_apply_loop,
                             args=({}, "0xO", {}, {}, ["wss://never-used"], [], {}), daemon=True)
        t.start()
        deadline = time.time() + 3
        while not d._head_listeners and time.time() < deadline:
            time.sleep(0.01)
        for k in range(3):
            d._on_head(_hdr(BASE + k), time.time(), None)
        deadline = time.time() + 3
        while len(seen) < 3 and time.time() < deadline:
            time.sleep(0.01)
        kill.set()
        t.join(timeout=3)
        assert seen == [BASE, BASE + 1, BASE + 2]
        out = capsys.readouterr().out
        assert "SNH: newHeads ← поток Denim" in out and "newHeads WS armed" not in out
    _with_state(monkeypatch, body)
