"""MW-D (14.10.2026): transmit Dual-обёртки — выбор N* между разлоком Atlas (T+5) и cutoff (T+6), флаг off = как было."""
from __future__ import annotations

import threading
import pytest
from types import SimpleNamespace
from unittest.mock import patch

from eth_abi import encode

import config
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, FeedInfo, MoonwellFeeds
from workers import moonwell_worker as mw


@pytest.fixture(autouse=True)
def _legacy_dual_cutoff(monkeypatch):
    """Тесты MW-D/MW-PAID-D писались при cutoff Dual 10 с и без пробы быстрого прокси (FP 06.11) — их механика."""
    monkeypatch.setattr(config, "MOONWELL_DUAL_CUTOFF_SEC", 10)
    monkeypatch.setattr(config, "MOONWELL_DUAL_FAST_PROXY", False)

AGG = "0x" + "ab" * 20
PROXY = "0x" + "cd" * 20
WETH_M = "0x" + "01" * 20
USDC_M = "0x" + "02" * 20
OCR2_AGG = "0x" + "ef" * 20
ORIGIN = 1_700_000_000
T = 1000                      # блок transmit
U = ORIGIN + 2 * T            # updatedAt = ts блока transmit (R2)


def _topic(n: int) -> str:
    return "0x" + format(n, "064x")


def _log(round_id=9):
    return {"address": AGG, "blockNumber": hex(T), "transactionHash": "0x" + "cd" * 32,
            "topics": [ANSWER_UPDATED_TOPIC, _topic(250_000_000_000), _topic(round_id)], "data": _topic(U)}


def _feeds():
    f = MoonwellFeeds(call=lambda *a: b"")
    f.by_market = {
        WETH_M: FeedInfo(m=WETH_M, symbol="WETH", token_decimals=18, feed="0x1", klass="dual_wrapper",
                         proxy=PROXY, aggregator=AGG, self_check=True),
        USDC_M: FeedInfo(m=USDC_M, symbol="USDC", token_decimals=6, feed="0x2", klass="ocr2_wrapper",
                         proxy="0x3", aggregator=OCR2_AGG, self_check=True),
    }
    f.by_agg = {AGG: [WETH_M], OCR2_AGG: [USDC_M]}
    return f


def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets_block=T, markets_ts=U)


CAND = {"borrower": "0x" + "11" * 20, "pair": {"gross_usd": 50}, "hf": 0.98}


def _run(verdict, now):
    with patch.object(config, "MOONWELL_DUAL_WRAPPER", True), \
         patch.object(config, "MOONWELL_SEND_OFFSET_SEC", -2.15), \
         patch.object(config, "MOONWELL_SERIES", 1), \
         patch("workers.moonwell_worker._candidates", return_value=[CAND]), \
         patch("workers.moonwell_worker._dual_unlocked", return_value=verdict) as unl, \
         patch("workers.moonwell_shot.submit") as submit:
        state = mw.WorkerState()
        mw._arm_round(_book(), _feeds(), _log(), state=state, now=now)
    return submit, unl, state


def test_feeds_dual_only_with_flag():
    f = _feeds()
    assert f.ocr2_aggregators() == [OCR2_AGG]
    assert f.ocr2_aggregators(True) == sorted([AGG, OCR2_AGG])
    assert f.markets_of(AGG) == [] and [x.m for x in f.markets_of(AGG, True)] == [WETH_M]
    assert f.pending_prices(AGG, 1) == {}


def test_flag_off_dual_round_is_ignored():
    with patch.object(config, "MOONWELL_DUAL_WRAPPER", False), \
         patch("workers.moonwell_worker._candidates", return_value=[CAND]) as cands, \
         patch("workers.moonwell_shot.submit") as submit:
        mw._arm_round(_book(), _feeds(), _log(), state=mw.WorkerState(), now=U)
    assert not cands.called and not submit.called


def test_unlocked_round_targets_t_plus_5():
    submit, unl, state = _run("yes", now=U + 10)          # решение уже наступило — сразу
    assert unl.call_args[0][1:] == (PROXY, U)
    kw = submit.call_args.kwargs
    assert (kw["kind"], kw["n_target"], kw["ts_target"]) == ("dual", T + 5, U + 10)
    assert kw["t_sends"] == [U + 10 - 2.15]
    # реактивный путь подавлен до блока cutoff + окно, а не только до T+5
    assert state.round_armed[CAND["borrower"]] >= T + 6


def test_not_unlocked_or_unread_targets_cutoff_t_plus_6():
    for verdict in ("no", "error"):
        submit, _, _ = _run(verdict, now=U + 10)
        kw = submit.call_args.kwargs
        assert (kw["n_target"], kw["ts_target"]) == (T + 6, U + 12), verdict
        assert kw["t_sends"] == [U + 12 - 2.15]


def test_decision_is_deferred_until_shortly_before_unlock_send():
    started = {}

    class FakeTimer:
        def __init__(self, wait, fn):
            started["wait"], started["fn"] = wait, fn
            self.daemon = False

        def start(self):
            started["started"] = True

    with patch("workers.moonwell_worker.threading.Timer", FakeTimer):
        submit, unl, _ = _run("yes", now=U + 1)
    assert started.get("started") and not submit.called and not unl.called
    # t_decide = ts(T+5) − 2.15 − DECIDE(1.5)
    assert abs(started["wait"] - (U + 10 - 2.15 - float(config.MOONWELL_DUAL_DECIDE_SEC) - (U + 1))) < 1e-9


def test_dual_unlocked_reads_proxy_updated_at():
    def book_with(updated):
        raw = encode(["uint80", "int256", "uint256", "uint256", "uint80"], [5, 1, updated, updated, 5])
        return SimpleNamespace(_call=lambda to, data, block: raw)
    assert mw._dual_unlocked(book_with(U), PROXY, U) == "yes"
    assert mw._dual_unlocked(book_with(U - 60), PROXY, U) == "no"

    def boom(*a):
        raise RuntimeError("429")
    assert mw._dual_unlocked(SimpleNamespace(_call=boom), PROXY, U) == "error"
