"""
DL (пролив 15.10 02:22:54): снайпер Morpho молчал 2.5 ч — deadlock пула confirm.
_confirm_sync исполняется в _confirm_pool, а хедж BR17d клал внутренние _ask_confirm в тот же пул
и ждал последнее звено без таймаута: каскад занял все потоки внешними проверками.
  DL-a — внутренние запросы хеджа в своём пуле;
  DL-b — предел ожидания решения (fail-closed);
  DL-c — сторож пулов: алерт и выход процесса.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from unittest.mock import patch

import pytest

import config
import workers.morpho_gate as mg


class _Slow:
    def __init__(self, delay, verdict):
        self.delay, self.verdict, self.calls = delay, verdict, 0

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.calls += 1
        time.sleep(self.delay)
        return (self.verdict, 10 ** 27, {"hf": 0.99})


def _patches(chain, deadline_s=3.0):
    return [patch.object(mg, "_get_confirm_fetchers", lambda: chain),
            patch.object(mg, "_CONFIRM_HEDGE_S", 0.02),
            patch.object(mg, "_CONFIRM_MAX_ENDPOINTS", 2),
            patch.object(mg, "_CONFIRM_SPREAD_N", 1),
            patch.object(mg, "_HEDGE_DEADLINE_S", deadline_s),
            patch.object(mg._cv, "fresh_guard", lambda: False)]


def _cascade(confirm_pool, n, chain, deadline_s=3.0, timeout=5.0):
    """n проверок разом в пуле confirm — как run_in_executor(_get_confirm_pool(), _confirm_sync)."""
    ps = _patches(chain, deadline_s)
    for p in ps:
        p.start()
    try:
        t0 = time.perf_counter()
        futs = [confirm_pool.submit(mg._confirm_sync, "0x" + f"{i:040x}",
                                    {"collateral_symbol": "WETH", "debt_symbol": "USDC"})
                for i in range(n)]
        done, not_done = wait(futs, timeout=timeout)
        return [f.result() for f in done], len(not_done), time.perf_counter() - t0
    finally:
        for p in reversed(ps):
            p.stop()


def test_cascade_wider_than_confirm_pool_completes():
    """DL-a: 8 проверок на 2 потока confirm — до фикса все висели навсегда."""
    confirm = ThreadPoolExecutor(2, thread_name_prefix="t_confirm")
    hedge = ThreadPoolExecutor(8, thread_name_prefix="t_hedge")
    chain = [("slow", _Slow(0.08, True), None), ("fast", _Slow(0.01, True), None)]
    with patch.object(mg, "_confirm_pool", confirm), patch.object(mg, "_hedge_pool", hedge):
        res, hung, dt = _cascade(confirm, 8, chain)
    assert hung == 0 and len(res) == 8
    assert all(r[0] is True for r in res)
    assert dt < 2.0
    confirm.shutdown(wait=False), hedge.shutdown(wait=False)


def test_deadline_releases_even_if_pools_are_shared():
    """DL-b: худший случай — хедж в том же пуле (как до фикса). Срок отпускает всех, fail-closed."""
    confirm = ThreadPoolExecutor(2, thread_name_prefix="t_shared")
    chain = [("slow", _Slow(0.05, True), None), ("fast", _Slow(0.05, True), None)]
    with patch.object(mg, "_confirm_pool", confirm), patch.object(mg, "_get_hedge_pool", lambda: confirm):
        res, hung, dt = _cascade(confirm, 4, chain, deadline_s=0.3, timeout=5.0)
    assert hung == 0
    assert any(r[0] is None for r in res)          # заклиненные отпущены «не решено», не выстрел
    assert dt < 3.0
    confirm.shutdown(wait=False)


def test_deadline_fail_closed_when_links_are_slow():
    chain = [("a", _Slow(1.0, True), None), ("b", _Slow(1.0, True), None)]
    ps = _patches(chain, deadline_s=0.2)
    for p in ps:
        p.start()
    try:
        t0 = time.perf_counter()
        r = mg._confirm_sync("0x" + "cd" * 20, {"collateral_symbol": "WETH", "debt_symbol": "USDC"})
        dt = time.perf_counter() - t0
    finally:
        for p in reversed(ps):
            p.stop()
    assert r[0] is None and dt < 0.8


def test_hedge_uses_own_pool():
    assert mg._get_hedge_pool() is not mg._get_confirm_pool()


class _Ticks:
    """KILL_EVENT для сторожа: n тиков, затем стоп."""
    def __init__(self, n):
        self.n = n

    def wait(self, _t=None):
        self.n -= 1
        return self.n < 0

    def is_set(self):
        return self.n < 0


class _Exit(Exception):
    pass


def _watchdog(pool, ticks, exit_sec):
    sent = []
    import core.kill_switch as ks
    import tg.notifier as tgn

    def _boom(code):
        raise _Exit(code)
    with patch.object(ks, "KILL_EVENT", _Ticks(ticks)), \
         patch.object(mg, "_confirm_pool", pool), patch.object(mg, "_hedge_pool", None), \
         patch.object(config, "MORPHO_CONFIRM_WATCHDOG_ALERT_SEC", 1.0, create=True), \
         patch.object(config, "MORPHO_CONFIRM_WATCHDOG_EXIT_SEC", exit_sec, create=True), \
         patch.object(config, "MORPHO_CONFIRM_WATCHDOG_PERIOD_SEC", 1.0, create=True), \
         patch.object(tgn, "send_direct", lambda t, *a, **k: sent.append(t)), \
         patch("os._exit", _boom), patch.object(mg.time, "sleep", lambda s: None):
        try:
            mg.confirm_pool_watchdog()
            return sent, None
        except _Exit as e:
            return sent, e.args[0]


def test_watchdog_alerts_and_exits_on_stuck_pool(capsys):
    stuck = ThreadPoolExecutor(1)
    gate = threading.Event()
    stuck.submit(gate.wait)
    try:
        sent, code = _watchdog(stuck, ticks=5, exit_sec=2.0)
    finally:
        gate.set()
        stuck.shutdown(wait=False)
    out = capsys.readouterr().out
    assert "[CONFIRM_WATCHDOG] 🔴 пул confirm" in out
    assert code == 1
    assert any("CONFIRM POOL STUCK" in t for t in sent)


def test_watchdog_silent_on_healthy_pool(capsys):
    ok = ThreadPoolExecutor(1)
    sent, code = _watchdog(ok, ticks=3, exit_sec=2.0)
    ok.shutdown(wait=False)
    assert code is None and sent == []
    assert "CONFIRM_WATCHDOG" not in capsys.readouterr().out


def test_watchdog_alert_only_when_exit_off():
    stuck = ThreadPoolExecutor(1)
    gate = threading.Event()
    stuck.submit(gate.wait)
    try:
        sent, code = _watchdog(stuck, ticks=3, exit_sec=0.0)
    finally:
        gate.set()
        stuck.shutdown(wait=False)
    assert code is None
    assert sum("CONFIRM POOL STUCK" in t for t in sent) == 1    # один алерт, без спама
