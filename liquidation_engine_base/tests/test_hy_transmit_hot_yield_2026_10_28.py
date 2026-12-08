"""HY (28.10): пока поток svr_transmit готовит выстрел, переборы Morpho в hot loop уступают GIL."""

import asyncio
import threading
import time

import config
from services import hot_prep
from workers import sniper_loop


def _burn(ms: float) -> None:
    """Чистый Python под GIL — как compute_live_hf_morpho / keccak на кандидата."""
    end = time.thread_time() + ms / 1000.0
    x = 0
    while time.thread_time() < end:
        x += 1


def _reset():
    hot_prep._n = 0
    hot_prep._until = 0.0


def test_inactive_yield_is_instant(monkeypatch):
    _reset()
    t0 = time.perf_counter()
    asyncio.run(hot_prep.yield_if_hot())
    assert time.perf_counter() - t0 < 0.01
    assert not hot_prep.active()


def test_flag_off_no_window(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_YIELD", False, raising=False)
    tok = hot_prep.enter()
    assert tok is None and not hot_prep.active()
    hot_prep.leave(tok)
    assert hot_prep.since(tok) == "hy=off"


def test_yield_waits_for_leave(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 1000.0, raising=False)
    tok = hot_prep.enter()
    threading.Timer(0.04, hot_prep.leave, args=(tok,)).start()
    t0 = time.perf_counter()
    asyncio.run(hot_prep.yield_if_hot())
    dt = time.perf_counter() - t0
    assert 0.03 <= dt < 0.5
    assert not hot_prep.active()
    assert hot_prep.since(tok).startswith("hy=1/")


def test_cap_releases_loop(monkeypatch):
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 30.0, raising=False)
    capped0 = hot_prep.get_stats()["capped"]
    tok = hot_prep.enter()                     # подготовка «зависла» — leave не зовётся
    t0 = time.perf_counter()
    asyncio.run(hot_prep.yield_if_hot())
    assert time.perf_counter() - t0 < 0.2
    assert hot_prep.get_stats()["capped"] == capped0 + 1
    hot_prep.leave(tok)
    assert hot_prep._n == 0


def test_since_counts_yield_in_progress(monkeypatch):
    """Строка выстрела печатается до leave(), уступка кончается после — счёт должен быть уже виден."""
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 1000.0, raising=False)
    tok = hot_prep.enter()
    seen = {}

    def report():
        seen["line"] = hot_prep.since(tok)
        hot_prep.leave(tok)
    threading.Timer(0.03, report).start()
    asyncio.run(hot_prep.yield_if_hot())
    assert seen["line"].startswith("hy=1/")


def test_nested_windows(monkeypatch):
    _reset()
    a, b = hot_prep.enter(), hot_prep.enter()   # cbETH и AERO в одном кадре
    hot_prep.leave(a)
    assert hot_prep.active()
    hot_prep.leave(b)
    assert not hot_prep.active()


def _prep_under_sweep(monkeypatch, flag: bool) -> tuple[float, float, int]:
    """Hot loop перебирает 400 кандидатов по 1 мс CPU (_morpho_dispatch); через 20 мс поток
    «svr_transmit» делает 15 мс CPU в окне HY. → (wall подготовки, её CPU, кандидатов до её конца)."""
    _reset()
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_YIELD", flag, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 500.0, raising=False)
    done = []
    res = {}

    async def run_one(i):
        _burn(1.0)
        done.append(time.perf_counter())
        return False

    def prep():
        tok = hot_prep.enter()
        t0, c0 = time.perf_counter(), time.thread_time()
        _burn(15.0)
        res["wall"] = (time.perf_counter() - t0) * 1000
        res["cpu"] = (time.thread_time() - c0) * 1000
        res["t_end"] = time.perf_counter()
        hot_prep.leave(tok)

    threading.Timer(0.02, prep).start()
    asyncio.run(sniper_loop._morpho_dispatch(400, run_one, 10 ** 6, 8))
    return res["wall"], res["cpu"], sum(1 for t in done if t < res["t_end"])


def test_gil_contention_measured(monkeypatch):
    w_off, c_off, _ = _prep_under_sweep(monkeypatch, False)
    w_on, c_on, _ = _prep_under_sweep(monkeypatch, True)
    print(f"HY off: wall={w_off:.0f} cpu={c_off:.0f} ms | HY on: wall={w_on:.0f} cpu={c_on:.0f} ms")
    assert w_on - c_on < 10.0                  # с окном подготовка ≈ своё CPU
    assert w_on < w_off
