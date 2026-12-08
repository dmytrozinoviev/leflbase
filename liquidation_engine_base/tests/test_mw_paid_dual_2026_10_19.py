"""MW-PAID-D (19.10.2026): платный разлок на Dual-обёртках — выстрел подписан на transmit и удержан до cutoff,
разлок Atlas во флешблоке (on_dual_unlock) или decide «yes» отправляют его сразу; флаг off — как было (MW-D)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
from analysis.moonwell_hf import EXP
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, FeedInfo, MoonwellFeeds
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw


@pytest.fixture(autouse=True)
def _legacy_dual_cutoff(monkeypatch):
    """Тесты MW-D/MW-PAID-D писались при cutoff Dual 10 с и без пробы быстрого прокси (FP 06.11) — их механика."""
    monkeypatch.setattr(config, "MOONWELL_DUAL_CUTOFF_SEC", 10)
    monkeypatch.setattr(config, "MOONWELL_DUAL_FAST_PROXY", False)

AGG = "0x" + "ab" * 20
PROXY = "0x" + "cd" * 20
WRAPPER = "0x" + "57" * 20
WETH_M = "0x" + "01" * 20
USDC_M = "0x" + "02" * 20
ORIGIN = 1_700_000_000
T = 1000
U = ORIGIN + 2 * T
B1 = "0x" + "11" * 20
B2 = "0x" + "22" * 20


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    shot._entries.clear()
    shot._skips.clear()
    mw._dual_paid.clear()
    mw._dual_unlock_blk.clear()
    monkeypatch.setattr(config, "moonwell_mode", lambda: "shadow")
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", True)
    monkeypatch.setattr(config, "MOONWELL_DUAL_WRAPPER", True)
    monkeypatch.setattr(config, "MOONWELL_PAID_DUAL", True)
    monkeypatch.setattr(config, "MOONWELL_PAID_MIN_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_PAID_GAS_EXTRA", 250_000)
    monkeypatch.setattr(config, "MOONWELL_MIN_PROFIT_USD", 0.5)
    monkeypatch.setattr(config, "MOONWELL_SEND_OFFSET_SEC", -2.15)
    monkeypatch.setattr(config, "MOONWELL_SERIES", 1)
    monkeypatch.setattr(mw, "enabled", lambda: True)
    yield
    shot._entries.clear()
    mw._dual_paid.clear()
    mw._dual_unlock_blk.clear()


def _topic(n: int) -> str:
    return "0x" + format(n, "064x")


def _log(round_id=9):
    return {"address": AGG, "blockNumber": hex(T), "transactionHash": "0x" + "cd" * 32,
            "topics": [ANSWER_UPDATED_TOPIC, _topic(250_000_000_000), _topic(round_id)], "data": _topic(U)}


def _feeds():
    f = MoonwellFeeds(call=lambda *a: b"")
    f.by_market = {WETH_M: FeedInfo(m=WETH_M, symbol="WETH", token_decimals=18, feed=WRAPPER, klass="dual_wrapper",
                                    proxy=PROXY, aggregator=AGG, self_check=True)}
    f.by_agg = {AGG: [WETH_M]}
    return f


def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets_block=T, markets_ts=U, markets={},
                           liquidation_incentive=int(1.10 * EXP))


def _cand(b):
    return {"borrower": b, "pair": {"gross_usd": 50}, "hf": 0.98}


def _run(verdict, now, cands=(B1,)):
    with patch("workers.moonwell_worker._candidates", return_value=[_cand(b) for b in cands]), \
         patch("workers.moonwell_worker._dual_unlocked", return_value=verdict), \
         patch("workers.moonwell_shot.submit") as submit, \
         patch("workers.moonwell_shot.fire_now", return_value=1) as fire_now:
        mw._arm_round(_book(), _feeds(), _log(), state=mw.WorkerState(), now=now)
    return submit, fire_now


def _calls(submit, fn):
    return [c for c in submit.call_args_list if c.args[0] is fn]


# ── воркер: transmit Dual-раунда ─────────────────────────────────────────────

def test_flag_off_is_mw_d_behaviour(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAID_DUAL", False)
    submit, _ = _run("yes", now=U + 10)
    assert not _calls(submit, mw._arm_paid_dual)
    assert len(_calls(submit, shot.arm)) == 1 and not mw._dual_paid


def test_paid_unlock_off_disables_dual_paid_too(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", False)
    submit, _ = _run("yes", now=U + 10)
    assert not _calls(submit, mw._arm_paid_dual)


def test_transmit_arms_held_paid_until_cutoff():
    submit, _ = _run("no", now=U + 10)
    paid = _calls(submit, mw._arm_paid_dual)
    assert len(paid) == 1
    kw = paid[0].kwargs
    # удержан до cutoff T+6 (тот же момент, что обычный выстрел cutoff), обёртка раунда
    assert (kw["n_hold"], kw["ts_target"], kw["hold_until"]) == (T + 6, U + 12, U + 12 - 2.15)
    assert kw["wrappers"] == {WETH_M: WRAPPER} and kw["agg"] == AGG and kw["t_block"] == T
    assert mw._dual_paid[AGG][:2] == (T, T + 6)


def test_decide_skips_paid_borrower_and_wakes_it_on_yes():
    started = {}

    class FakeTimer:
        def __init__(self, wait, fn):
            started["fn"] = fn
            self.daemon = False

        def start(self):
            pass

    with patch("workers.moonwell_worker.threading.Timer", FakeTimer), \
         patch("workers.moonwell_worker._candidates", return_value=[_cand(B1), _cand(B2)]), \
         patch("workers.moonwell_shot.submit"):
        mw._arm_round(_book(), _feeds(), _log(), state=mw.WorkerState(), now=U + 1)
    mw._dual_paid[AGG][2].add(B1)                     # платный B1 подписан пулом
    with patch("workers.moonwell_worker._dual_unlocked", return_value="yes"), \
         patch("workers.moonwell_shot.submit") as submit, \
         patch("workers.moonwell_shot.fire_now", return_value=1) as fire_now:
        started["fn"]()
    free = _calls(submit, shot.arm)
    assert [c.args[1]["borrower"] for c in free] == [B2]          # B1 второй раз не стреляется
    assert free[0].kwargs["n_target"] == T + 5
    fire_now.assert_called_once_with(B1, T + 6)                    # разлок прошёл мимо ленты — сейчас


def test_decide_no_unlock_keeps_paid_held():
    def sub(fn, *a, **k):                         # пул подписал платный B1 до decide
        if fn is mw._arm_paid_dual:
            mw._dual_paid[AGG][2].add(a[0]["borrower"])
    with patch("workers.moonwell_worker._candidates", return_value=[_cand(B1)]), \
         patch("workers.moonwell_worker._dual_unlocked", return_value="no"), \
         patch("workers.moonwell_shot.submit", side_effect=sub) as submit, \
         patch("workers.moonwell_shot.fire_now") as fire_now:
        mw._arm_round(_book(), _feeds(), _log(), state=mw.WorkerState(), now=U + 10)
    assert not fire_now.called                                     # ждёт cutoff в fire_at
    assert not _calls(submit, shot.arm)


# ── хук разлока из ленты флешблоков ──────────────────────────────────────────

def test_unlock_wakes_signed_paid_of_round():
    mw._dual_paid[AGG] = (T, T + 6, {B1, B2})
    with patch("workers.moonwell_shot.fire_now", return_value=1) as fire_now:
        assert mw.on_dual_unlock(AGG.upper().replace("0X", "0x"), T + 1) == 2
    assert sorted(c.args for c in fire_now.call_args_list) == sorted([(B1, T + 6), (B2, T + 6)])
    assert mw._dual_unlock_blk[AGG] == T + 1


def test_unlock_before_transmit_block_or_other_agg_is_ignored():
    mw._dual_paid[AGG] = (T, T + 6, {B1})
    with patch("workers.moonwell_shot.fire_now") as fire_now:
        assert mw.on_dual_unlock(AGG, T - 3) == 0
        assert mw.on_dual_unlock("0x" + "99" * 20, T + 1) == 0
    assert not fire_now.called


def test_unlock_flag_off_is_noop(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAID_DUAL", False)
    mw._dual_paid[AGG] = (T, T + 6, {B1})
    with patch("workers.moonwell_shot.fire_now") as fire_now:
        assert mw.on_dual_unlock(AGG, T + 1) == 0
    assert not fire_now.called and not mw._dual_unlock_blk


def test_arm_paid_dual_registers_and_fires_if_unlock_already_seen():
    mw._dual_paid[AGG] = (T, T + 6, set())
    mw._dual_unlock_blk[AGG] = T + 1                               # разлок пришёл, пока план и подпись
    signed = [{"status": "signed", "borrower": B1}]
    with patch("workers.moonwell_shot.arm_paid", return_value=signed) as ap, \
         patch("workers.moonwell_shot.fire_now", return_value=1) as fire_now:
        mw._arm_paid_dual(_cand(B1), _book(), agg=AGG, t_block=T, wrappers={WETH_M: WRAPPER}, hold_until=U + 9.85,
                          ts_target=U + 12, n_hold=T + 6, round_key=(AGG, 9), lane_idx=0)
    assert ap.call_args.kwargs["hold_until"] == U + 9.85
    assert B1 in mw._dual_paid[AGG][2]
    fire_now.assert_called_once_with(B1, T + 6)


def test_arm_paid_dual_below_threshold_not_registered():
    mw._dual_paid[AGG] = (T, T + 6, set())
    with patch("workers.moonwell_shot.arm_paid", return_value=[]), \
         patch("workers.moonwell_shot.fire_now") as fire_now:
        mw._arm_paid_dual(_cand(B1), _book(), agg=AGG, t_block=T, wrappers={WETH_M: WRAPPER}, hold_until=U + 9.85,
                          ts_target=U + 12, n_hold=T + 6, round_key=(AGG, 9), lane_idx=0)
    assert not mw._dual_paid[AGG][2] and not fire_now.called


# ── arm_paid с удержанием ────────────────────────────────────────────────────

def _pair(m_coll=WETH_M):
    return {"m_loan": USDC_M, "m_coll": m_coll, "coll_sym": "WETH", "loan_sym": "USDC",
            "quote": {"repay": 10 ** 20, "redeem": 10 ** 21, "seize": 1}, "repay_usd": 100.0,
            "redeem_usd": 106.7, "gross_usd": 6.7, "p_loan": EXP}


def _arm_held(monkeypatch, est):
    monkeypatch.setattr(shot, "plan", lambda pair, _m: {"repay": 10 ** 20, "redeem": 10 ** 21, "legs": [],
                                                        "out": 1.0, "gas": 1_000_000, "gas_usd": 0.10,
                                                        "est_usd": est})
    monkeypatch.setattr(shot, "encode_liquidate", lambda *a, **k: b"\x01" * 4)
    monkeypatch.setattr(shot, "encode_liquidate_paid", lambda *a, **k: b"\x02" * 4)
    hold = time.time() + 9
    got = shot.arm_paid({"borrower": B1, "pair": _pair(), "hf": 0.99}, _book(), wrappers={WETH_M: WRAPPER},
                        t_sends=[hold], ts_target=int(hold) + 2, n_target=T + 6, round_key=(AGG, 9),
                        hold_until=hold)
    return got, hold


def test_arm_paid_held_sends_at_hold_not_now(monkeypatch):
    got, hold = _arm_held(monkeypatch, est=40.0)
    assert len(got) == 1 and got[0]["kind"] == "paid" and got[0]["calldata"] == b"\x02" * 4
    assert got[0]["t_sends"] == [hold]


def test_arm_paid_held_below_threshold_returns_nothing(monkeypatch, capsys):
    got, _ = _arm_held(monkeypatch, est=1.0)
    assert got == []                                               # обычный выстрел — решение MW-D, не здесь
    assert "paid skip" in capsys.readouterr().out
