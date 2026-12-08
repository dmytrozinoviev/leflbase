"""HY-BG (28.10): фоновые переборы ждут окно подписи; потоки подготовки и event loop — нет; сэмплер gil=."""

import asyncio
import threading
import time

import config
from services import hot_prep


def _reset():
    hot_prep._n = 0
    hot_prep._until = 0.0
    hot_prep._holders.clear()


def _burn(ms: float) -> None:
    end = time.thread_time() + ms / 1000.0
    x = 0
    while time.thread_time() < end:
        x += 1


def _run_in(name, fn):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("dt", fn()), name=name)
    t.start()
    t.join(2)
    return out.get("dt")


def _timed_wait(bg=True):
    t0 = time.perf_counter()
    hot_prep.wait_if_hot(bg=bg)
    return time.perf_counter() - t0


def test_background_thread_waits_until_leave(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 500.0, raising=False)
    tok = hot_prep.enter()
    threading.Timer(0.05, hot_prep.leave, args=(tok,)).start()
    dt = _run_in("svr_warm_oracle_0", _timed_wait)
    assert 0.04 <= dt < 0.3
    assert hot_prep.get_stats()["bg_yields"] >= 1


def test_prep_threads_never_wait_own_window(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 500.0, raising=False)
    tok = hot_prep.enter()
    try:
        for name in ("svr_transmit_0", "svr_shadow_prep_0", "mw_shot_1", "svr_prep_io_2", "seq_direct_0"):
            assert _run_in(name, _timed_wait) < 0.01, name
    finally:
        hot_prep.leave(tok)


def test_event_loop_thread_never_sleeps(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 500.0, raising=False)
    tok = hot_prep.enter()

    async def coro():
        return _timed_wait()
    try:
        assert asyncio.run(coro()) < 0.01
    finally:
        hot_prep.leave(tok)


def test_bg_flag_off(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 500.0, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_BG", False, raising=False)
    tok = hot_prep.enter()
    try:
        assert _run_in("moonwell", _timed_wait) < 0.01
        # прежние точки (svr_round, FT) от флага не зависят
        threading.Timer(0.03, hot_prep.leave, args=(tok,)).start()
        assert _run_in("svr_round_0", lambda: _timed_wait(bg=False)) >= 0.02
    finally:
        hot_prep.leave(tok)


def test_sampler_names_gil_holder(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 300.0, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_SAMPLE", True, raising=False)
    stop = threading.Event()

    def hog():
        while not stop.is_set():
            _burn(1)
    t = threading.Thread(target=hog, name="mw_rounds", daemon=True)
    t.start()
    tok = hot_prep.enter()
    try:
        time.sleep(0.08)
        s = hot_prep.since(tok)
    finally:
        hot_prep.leave(tok)
        stop.set()
        t.join(1)
    assert "gil=" in s and "mw_rounds:" in s, s


def test_bg_yield_shortens_prep_under_contention(monkeypatch):
    """Фоновый перебор с точками уступки каждые ~1 мс: подпись (15 мс CPU) идёт почти без ожидания GIL."""
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 300.0, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_SAMPLE", False, raising=False)

    def measure(bg_on: bool) -> float:
        monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_BG", bg_on, raising=False)
        stop = threading.Event()

        def scan():
            while not stop.is_set():
                hot_prep.wait_if_hot(bg=True)
                _burn(1)
        hogs = [threading.Thread(target=scan, name=f"svr_warm_{i}", daemon=True) for i in range(3)]
        for h in hogs:
            h.start()
        time.sleep(0.02)
        res = {}

        def prep():
            tok = hot_prep.enter()
            t0 = time.perf_counter()
            _burn(15)
            res["wall"] = (time.perf_counter() - t0) * 1000.0
            hot_prep.leave(tok)
        p = threading.Thread(target=prep, name="svr_transmit_0")
        p.start()
        p.join(2)
        stop.set()
        for h in hogs:
            h.join(1)
        return res["wall"]

    off = measure(False)
    on = measure(True)
    assert on < off
    assert on < 30.0, (on, off)
