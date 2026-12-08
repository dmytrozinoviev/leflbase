"""
PR2132-A (пролив 17.10 21:32/21:38) — подготовка раунда SVR_SHOT не ждёт узлы.

Раунды cbXRP 23/32 цели готовились ~5 с: latestRoundData → refresh_once пулов v5 → confirm —
последовательно, узлы в 429/таймаутах. Atlas разлочил через 3.0–3.7 с → подписано 0.
SVR_SHOT_FAST_PREP=1: фид и пулы читаются параллельно с confirm, подпись ждёт пулы не дольше
SVR_SHOT_POOLS_WAIT_MS, свежий снимок воркера не перечитывается.
"""
import time as _time

import pytest
from types import SimpleNamespace

import config
from services import v5_pool_state as pools
from workers import morpho_gate, svr_shot

from tests.test_b4b_svr_shot_live_2026_09_28 import (  # noqa: F401 — фикстура _env
    _FakeAdapter, _env, _operator, _put, _round, _wire)

class _JointAdapter(_FakeAdapter):
    def plan_liquidation(self, record, fresh=None, pool_overlay=None):
        p = super().plan_liquidation(record, fresh)
        p["legs"] = []
        return p


_STATE = {"oracle_price": 152 * 10 ** 34, "collateral_raw": 10 ** 24,
          "borrow_raw": 5 * 10 ** 11, "borrow_shares": 1, "hf": 1.03}


def _slow_confirm(delay):
    def f(b, r):
        _time.sleep(delay)
        return (False, _STATE["oracle_price"], dict(_STATE), "t")
    return f


def _setup(monkeypatch, env, *, fast, feed_s=0.0, pools_s=0.0, confirm_s=0.0, age=None,
           applied=(683, 152_000_000), n=1):
    monkeypatch.setattr(config, "SVR_SHOT_FAST_PREP", fast, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    for i in range(n):
        _put(env, f"0xbig{i}", debt_usd=79_623 - i)
    ad = _JointAdapter([_operator(7)])
    scheduled, ev_block, now = _wire(monkeypatch, ad, applied=applied,
                                     confirm=_slow_confirm(confirm_s))

    def feed(asset):
        _time.sleep(feed_s)
        return applied
    monkeypatch.setattr(svr_shot, "applied_answer", feed)
    refreshed = []

    def refresh(w3=None):
        _time.sleep(pools_s)
        refreshed.append(1)
        return 0
    monkeypatch.setattr(pools, "refresh_once", refresh)
    monkeypatch.setattr(pools, "state_age", lambda now=None: age)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    return refreshed


def _arm():
    t = _time.perf_counter()
    out = svr_shot.arm_live(("cbXRP", 684))
    return out, _time.perf_counter() - t


def test_fast_reads_feed_and_pools_alongside_confirm(monkeypatch, _env, capsys):
    """Фид 0.3 с, пулы 0.3 с, confirm 0.3 с: было ≥0.9 с подряд, стало ~0.3–0.4 с."""
    _setup(monkeypatch, _env, fast=True, feed_s=0.3, pools_s=0.3, confirm_s=0.3)
    out, dt = _arm()
    assert len(out) == 1
    assert dt < 0.7
    line = [l for l in capsys.readouterr().out.splitlines() if "prep_steps" in l][0]
    assert "fast=on" in line and "signed=1" in line and "confirm=" in line


def test_flag_off_is_sequential_as_before(monkeypatch, _env, capsys):
    _setup(monkeypatch, _env, fast=False, feed_s=0.3, pools_s=0.3, confirm_s=0.3)
    out, dt = _arm()
    assert len(out) == 1
    assert dt >= 0.85
    line = [l for l in capsys.readouterr().out.splitlines() if "prep_steps" in l][0]
    assert "fast=off" in line and "feed=" in line and "pools=" in line   # метрика в обоих состояниях


def test_slow_pools_do_not_hold_the_signature(monkeypatch, _env, capsys):
    """Узел пулов висит 2 с (17.10: таймаут чтения 3–8 с) — подпись через ≤ POOLS_WAIT_MS."""
    monkeypatch.setattr(config, "SVR_SHOT_POOLS_WAIT_MS", 200.0, raising=False)
    _setup(monkeypatch, _env, fast=True, pools_s=2.0)
    out, dt = _arm()
    assert len(out) == 1
    assert dt < 1.0
    assert "pools=-1" in capsys.readouterr().out


def test_fresh_worker_snapshot_is_not_reread(monkeypatch, _env):
    refreshed = _setup(monkeypatch, _env, fast=True, age=1.0)
    out, _ = _arm()
    assert len(out) == 1 and refreshed == []


def test_stale_snapshot_is_reread(monkeypatch, _env):
    refreshed = _setup(monkeypatch, _env, fast=True, age=30.0)
    out, _ = _arm()
    assert len(out) == 1 and refreshed == [1]


def test_already_applied_round_skipped_once_for_all_targets(monkeypatch, _env):
    _setup(monkeypatch, _env, fast=True, applied=(684, 144_400_000), n=3)
    out, _ = _arm()
    assert out == []
    assert svr_shot._live_skips == {"already_applied": 1}
    assert svr_shot._stats["live_rounds"] == 0


def test_feed_failure_skips_round(monkeypatch, _env):
    _setup(monkeypatch, _env, fast=True, applied=None, n=2)
    out, _ = _arm()
    assert out == [] and svr_shot._live_skips == {"feed_read": 1}


def test_rpc_race_takes_first_good_answer(monkeypatch):
    """Первый узел висит/429, второй отвечает — ответ без ожидания первого."""
    monkeypatch.setattr(svr_shot, "_urls", lambda: ["http://slow", "http://bad", "http://good"])
    monkeypatch.setattr(config, "SVR_SHOT_FEED_TIMEOUT_SEC", 1.5, raising=False)

    class _R:
        def __init__(self, j):
            self._j = j

        def json(self):
            return self._j

    def post(url, json=None, timeout=None):
        if url == "http://slow":
            _time.sleep(1.0)
            return _R({"result": "0xslow"})
        if url == "http://bad":
            return _R({"error": {"code": 429}})
        _time.sleep(0.05)
        return _R({"result": "0xgood"})
    monkeypatch.setattr(svr_shot, "_http", lambda: SimpleNamespace(post=post))
    t = _time.perf_counter()
    assert svr_shot._rpc_race("eth_call", []) == "0xgood"
    assert _time.perf_counter() - t < 0.5


def test_rpc_race_all_fail_raises(monkeypatch):
    monkeypatch.setattr(svr_shot, "_urls", lambda: ["http://a", "http://b"])

    def post(url, json=None, timeout=None):
        raise ConnectionError("down")
    monkeypatch.setattr(svr_shot, "_http", lambda: SimpleNamespace(post=post))
    with pytest.raises(RuntimeError):
        svr_shot._rpc_race("eth_call", [])


def test_warm_oracles_do_not_take_prep_threads(monkeypatch):
    """Прогрев оракулов при FAST_PREP — в своём пуле: подготовка раунда не стоит в очереди за ним."""
    monkeypatch.setattr(config, "SVR_SHOT_FAST_PREP", True, raising=False)
    sub = []
    monkeypatch.setattr(svr_shot, "_warm_pool", lambda: type("P", (), {"submit": lambda s, f: sub.append(f)})())
    svr_shot._warm_inflight.clear()
    svr_shot._warm_oracles(["0x00000000000000000000000000000000000000dd"])
    assert len(sub) == 1
    svr_shot._warm_inflight.clear()


def test_pool_state_age():
    now = 1000.0
    with pools._lock:
        saved = dict(pools._state)
        pools._state.clear()
        pools._state.update({"0xa": {"ts": 990.0}, "0xb": {"ts": 997.0}})
    try:
        assert pools.state_age(now) == pytest.approx(10.0)
    finally:
        with pools._lock:
            pools._state.clear()
            pools._state.update(saved)
