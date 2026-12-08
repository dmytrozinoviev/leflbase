"""MTK + SPM (04.11.2026).

MTK: 0x13258bee WETH/wstETH — чужой платный LiquidateBorrow в блоке N*-4, мы подписали dual через 2.7 с и
     выстрелили в N* → MoonwellSkipped(healthy), газ $0.72. Чужое взятие снимает подписанные и запрещает новые.
SPM: sentinel при исчерпанном пуле чтения брал urls[0] = Chainstack под суточным потолком RPC_BUDGET и
     повторял локальный отказ каждые 15 мс (≈30k строк/ч).
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import config
from workers import moonwell_shot as shot
from workers import moonwell_tg as mwtg
from workers import sniper_oracle as so

from tests.test_mw_tg_2026_10_14 import BORROWER, OTHER, OURS, _book, _liq_log


@pytest.fixture
def mw(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_TG", False)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", OURS)
    monkeypatch.setattr(config, "MOONWELL_TAKEN_HOLD_SEC", 30.0)
    mwtg._liqs.clear()
    shot._entries.clear()
    shot._skips.clear()
    yield
    shot._entries.clear()


def _entry(borrower=BORROWER, **kw):
    e = {"kind": "dual", "borrower": borrower, "status": "signed", "nonce": 241,
         "operator": SimpleNamespace(address="0x" + "1c" * 20), "t_send": time.time() + 1.0,
         "pair": {"coll_sym": "wstETH", "loan_sym": "WETH"}, "plan": {"est_usd": 10.33}}
    e.update(kw)
    e.setdefault("group", [e])
    shot._entries.append(e)
    return e


# ── MTK ───────────────────────────────────────────────────────────────────────

def test_foreign_liquidation_releases_signed_shot_of_that_borrower(mw, capsys):
    mine = _entry()
    other = _entry(borrower="0x" + "02" * 20)
    direct = _entry(t_direct=time.time())                 # уже в секвенсере — не трогаем
    mwtg.on_log(_book(), None, _liq_log(block=53507231), head=53507231, head_ts=1)
    assert mine["status"] == "taken" and mine["taken"]
    assert other["status"] == "signed" and not other.get("taken")
    assert direct["status"] == "signed"
    assert shot.taken_recently(BORROWER)[0] == 53507231
    assert "[MW_SHOT] taken 0x01010101 block=53507231" in capsys.readouterr().out


def test_ours_and_catchup_do_not_mark(mw):
    e = _entry()
    mwtg.on_log(_book(), None, _liq_log(liquidator=OURS), head=101, head_ts=1)
    mwtg.on_log(_book(), None, _liq_log(block=100), head=100 + config.MOONWELL_TG_MISSED_MAX_AGE_BLOCKS + 1,
                head_ts=1)
    assert e["status"] == "signed" and shot.taken_recently(BORROWER) is None


def test_arm_skips_taken_borrower_within_hold(mw):
    shot.mark_taken(BORROWER, 53507231)
    pair = {"coll_sym": "wstETH", "loan_sym": "WETH", "p_loan": 10 ** 36}
    out = shot._arm_planned({"borrower": BORROWER, "hf": 0.9958}, {"est_usd": 10.33}, pair, {}, 11 * 10 ** 17,
                            mode="live", kind="dual", t_sends=[time.time() + 1], ts_target=0, n_target=53507235)
    assert out == [] and shot._skips.get("taken") == 1


def test_hold_expires_and_zero_disables(mw, monkeypatch):
    shot.mark_taken(BORROWER, 1, now=time.time() - 31)
    assert shot.taken_recently(BORROWER) is None
    monkeypatch.setattr(config, "MOONWELL_TAKEN_HOLD_SEC", 0.0)
    e = _entry()
    assert shot.mark_taken(BORROWER, 2) == 0 and e["status"] == "signed"
    assert shot.taken_recently(BORROWER) is None


def test_fire_at_aborts_taken_entry(mw, monkeypatch, capsys):
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    e = _entry(t_send=time.time() - 0.01, taken=True)
    asyncio.run(shot.fire_at(e))
    assert e["status"] == "taken"
    assert "[MW_SHOT] abort taken" in capsys.readouterr().out


# ── SPM ───────────────────────────────────────────────────────────────────────

CS, BL, PN = "https://cs.example/k", "https://bl.example", "https://pn.example"


def test_pick_skips_budget_closed_url(monkeypatch):
    from services import rpc_budget as rb
    monkeypatch.setattr(rb, "is_closed", lambda u: u == CS)
    assert so._pick_read_url([CS, BL, PN]) == BL


def test_pick_exhausted_returns_soonest_not_first(monkeypatch):
    from services import rpc_budget as rb
    monkeypatch.setattr(rb, "is_closed", lambda u: u == CS)
    now = time.time()
    so._read_url_slow_until.update({CS: now + 5, BL: now + 100, PN: now + 50})
    assert so._pick_read_url([CS, BL, PN]) == PN
    assert so._read_retry_sleep([CS, BL, PN]) == so._READ_EXHAUSTED_BACKOFF_SEC


def test_retry_sleep_normal_when_pool_has_free_url(monkeypatch):
    from services import rpc_budget as rb
    monkeypatch.setattr(rb, "is_closed", lambda u: False)
    so._read_url_slow_until[CS] = time.time() + 100
    assert so._read_retry_sleep([CS, BL]) == so._ORACLE_POLL_INTERVAL_MS / 1000


def test_mark_on_cooling_url_extends_silently(capsys):
    so._mark_read_url_slow(BL, "receipt err: x", "sentinel SOL")
    first = so._read_url_slow_until[BL]
    assert "read-rpc slow" in capsys.readouterr().out
    time.sleep(0.01)
    so._mark_read_url_slow(BL, "receipt err: x", "sentinel SOL")
    assert so._read_url_slow_until[BL] > first
    assert capsys.readouterr().out == ""


# ── MTK-2: пути Moonwell ──────────────────────────────────────────────────────

def _arm(kind):
    pair = {"coll_sym": "wstETH", "loan_sym": "WETH", "p_loan": 10 ** 36}
    return shot._arm_planned({"borrower": BORROWER, "hf": 0.99}, {"est_usd": 0.01}, pair, {}, 11 * 10 ** 17,
                             mode="live", kind=kind, t_sends=[time.time()], ts_target=0, n_target=1)


def test_reactive_mw_rest_not_held_by_taken(mw):
    """Путь 5/7 (MW-REST — добор остатка после чужой ликвидации): допускает предпроверка контракта, не метка."""
    shot.mark_taken(BORROWER, 1)
    assert _arm("reactive") == [] and "taken" not in shot._skips      # дошёл до порога прибыли
    assert shot._skips.get("low_profit") == 1
    for kind in ("ocr2", "dual", "paid"):
        _arm(kind)
    assert shot._skips.get("taken") == 3


def test_mark_taken_skips_reactive_entry(mw):
    r = _entry(kind="reactive")
    shot.mark_taken(BORROWER, 1)
    assert r["status"] == "signed" and not r.get("taken")


def test_fire_now_does_not_wake_taken(mw):
    """Пути 4/6: ранний разлок не будит взятый чужим (иначе _direct мимо abort в fire_at)."""
    e = _entry(n_target=7, taken=True)
    assert shot.fire_now(BORROWER, 7) == 0 and e["t_send"] > time.time()


def test_direct_refuses_taken(mw, monkeypatch):
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    e = _entry(t_send=time.time(), taken=True)
    assert shot._direct(e) is False and not e.get("t_direct")


def test_mark_taken_releases_top_down(mw, monkeypatch):
    """Два выстрела заёмщика на одной полосе (серия): откат сверху — оба, а не «подпёрт»."""
    from cache import operator_pool as op_pool
    op = SimpleNamespace(address="0x" + "1c" * 20)
    top_nonce = [12]

    def _rel(o, n):
        if n != top_nonce[0]:
            return False
        top_nonce[0] -= 1
        return True
    monkeypatch.setattr(op_pool, "is_registered", lambda o: True)
    monkeypatch.setattr(op_pool, "release_if_top_for", _rel)
    a = _entry(nonce=11, operator=op)
    b = _entry(nonce=12, operator=op)
    shot.mark_taken(BORROWER, 1)
    assert a["status"] == "taken" and b["status"] == "taken"
