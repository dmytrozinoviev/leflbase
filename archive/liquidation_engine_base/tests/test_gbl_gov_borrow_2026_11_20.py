"""GBL (20.11.2026): путь 8 — полоса «взаймы» на событие governance вместо ручного scripts/mw_gov_lane.sh."""
from __future__ import annotations

import time

from eth_account import Account

import config
from cache import operator_pool as op_pool
from tests.test_mw_gov_2026_10_17 import QUEUE_TX, _book, sent  # noqa: F401 — фикстура
from tests.test_mw_gov_fire_2026_10_27 import BORROWER, _shot, lane  # noqa: F401 — фикстура
from workers import moonwell_gov as gov
from workers import moonwell_gov_fire as gfire

ETA = 1793051417
A_RICH = Account.from_key("0x" + "11" * 32)
A_MID = Account.from_key("0x" + "22" * 32)
A_POOR = Account.from_key("0x" + "33" * 32)
_real_alloc = op_pool.allocate_nonce_for


def _reg(acct, n):
    op_pool.register(acct, n)
    op_pool.end_borrow(acct.address, gfire.BORROW_WHO)


# ── пул nonce ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_borrowed_lane_denies_others_and_serves_owner():
    _reg(A_RICH, 10)
    st = op_pool._registry[A_RICH.address.lower()]
    st.last_alloc_ts = 0.0
    assert op_pool.try_borrow(A_RICH.address, "gov", time.time() + 30, chain=10, idle_sec=5) == ""
    assert op_pool.allocate_nonce_for(A_RICH) == -1                        # V6/MVT/… получают no_nonce
    assert op_pool.allocate_nonce_for(A_RICH, who="gov") == 10
    assert op_pool.allocate_nonce_for(A_RICH, who="gov") == 11
    assert op_pool.borrowed_by(A_RICH.address) == "gov"
    assert op_pool.end_borrow(A_RICH.address, "gov") == 1                   # одна отклонённая выдача
    assert op_pool.allocate_nonce_for(A_RICH) == 12 and op_pool.borrowed_by(A_RICH.address) == ""


def test_borrow_refused_when_lane_busy():
    _reg(A_MID, 5)
    st = op_pool._registry[A_MID.address.lower()]
    st.last_alloc_ts = 0.0
    assert "nonce в процессе" in op_pool.try_borrow(A_MID.address, "gov", time.time() + 30, chain=4, idle_sec=5)
    op_pool.allocate_nonce_for(A_MID)                                        # стоящая условная tx: 5 выдан
    assert "nonce в процессе" in op_pool.try_borrow(A_MID.address, "gov", time.time() + 30, chain=5, idle_sec=5)
    st.reset(5)
    st.last_alloc_ts = time.time()
    assert "выдавала nonce" in op_pool.try_borrow(A_MID.address, "gov", time.time() + 30, chain=5, idle_sec=5)


def test_borrow_expires_by_itself():
    _reg(A_POOR, 3)
    op_pool._registry[A_POOR.address.lower()].last_alloc_ts = 0.0
    assert op_pool.try_borrow(A_POOR.address, "gov", time.time() - 1, chain=3, idle_sec=0) == ""
    assert op_pool.borrowed_by(A_POOR.address) == "" and op_pool.allocate_nonce_for(A_POOR) == 3


# ── выбор полосы ────────────────────────────────────────────────────────────────────────────────────────────────


def _chain(monkeypatch, bal: dict, ops: dict, nonces: dict):
    monkeypatch.setattr(op_pool, "list_operators", lambda: [A_POOR, A_MID, A_RICH])
    monkeypatch.setattr(gfire, "_chain_balance", lambda a: bal[a])
    monkeypatch.setattr(gfire, "_v2_operator", lambda a: ops[a])
    monkeypatch.setattr(gfire, "_chain_nonces", lambda a: nonces[a])
    monkeypatch.setattr("workers.svr_shot.held_operator_addresses", lambda: set())


def test_borrow_picks_richest_free_operator(monkeypatch):
    for a, n in ((A_RICH, 20), (A_MID, 30), (A_POOR, 40)):
        _reg(a, n)
        op_pool._registry[a.address.lower()].last_alloc_ts = 0.0
    _chain(monkeypatch,
           bal={A_RICH.address: 26 * 10 ** 16, A_MID.address: 15 * 10 ** 16, A_POOR.address: 10 ** 15},
           ops={A_RICH.address: False, A_MID.address: True, A_POOR.address: True},     # самый богатый — не оператор V2
           nonces={A_RICH.address: (20, 20), A_MID.address: (30, 30), A_POOR.address: (40, 40)})
    p = {"key": QUEUE_TX, "eta": ETA}
    acct, notes = gfire.borrow_lane(p, int(time.time()) + 60)
    assert acct is A_MID and p["lane"] == A_MID.address
    assert any("не оператор V2" in x for x in notes)
    assert op_pool.allocate_nonce_for(A_MID) == -1
    gfire.release_lane(p, "тест")
    assert op_pool.allocate_nonce_for(A_MID) == 30


def test_borrow_skips_standing_tx_and_fails_loud(monkeypatch):
    for a, n in ((A_RICH, 20), (A_MID, 30), (A_POOR, 40)):
        _reg(a, n)
        op_pool._registry[a.address.lower()].last_alloc_ts = 0.0
    _chain(monkeypatch,
           bal={A_RICH.address: 26 * 10 ** 16, A_MID.address: 15 * 10 ** 16, A_POOR.address: 10 ** 15},
           ops={A_RICH.address: True, A_MID.address: True, A_POOR.address: True},
           nonces={A_RICH.address: (20, 21), A_MID.address: (None, 30), A_POOR.address: (40, 40)})
    p = {"key": QUEUE_TX, "eta": ETA}
    acct, notes = gfire.borrow_lane(p, int(time.time()) + 60)
    assert acct is None and "lane" not in p
    assert any("стоящая tx" in x for x in notes) and any("не прочитан" in x for x in notes)
    assert any("баланс" in x for x in notes)                                  # A_POOR 0.001 < 0.01


# ── выстрел с занятой полосы ─────────────────────────────────────────────────────────────────────────────────────


def test_fire_uses_borrowed_lane_and_tail_nonce(lane, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_BORROW", True)
    _reg(A_MID, 50)
    op_pool._registry[A_MID.address.lower()].last_alloc_ts = 0.0
    assert op_pool.try_borrow(A_MID.address, "gov", time.time() + 60, chain=50, idle_sec=0) == ""
    monkeypatch.setattr(op_pool, "allocate_nonce_for", _real_alloc)        # фикстура подменила — нужен настоящий
    monkeypatch.setattr(op_pool, "list_operators", lambda: [A_MID])
    monkeypatch.setattr(gfire, "plan_shots", lambda book, victims, prices, ts, detail=None:
                        ([_shot(BORROWER, 160.0, 2_000_000)], {}))
    p = {"key": QUEUE_TX, "eta": ETA, "vaa": "0x01", "lane": A_MID.address}
    e = gfire.fire(_book(), p, [{"a": BORROWER}], {})
    assert e is not None and e["operator"] is A_MID and e["nonce"] == 50
    assert op_pool.allocate_nonce_for(A_MID) == -1                           # займ держится до ETA + хвост
    op_pool.end_borrow(A_MID.address, "gov")


def test_fire_without_free_lane_skips(lane, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_BORROW", True)
    monkeypatch.setattr(gfire, "borrow_lane", lambda p, ts: (None, ["x: стоящая tx"]))
    monkeypatch.setattr(gfire, "plan_shots", lambda book, victims, prices, ts, detail=None:
                        ([_shot(BORROWER, 160.0, 2_000_000)], {}))
    assert gfire.fire(_book(), {"key": QUEUE_TX, "eta": ETA, "vaa": "0x01"}, [{"a": BORROWER}], {}) is None
    assert lane == []


def test_borrow_prep_skips_without_victims(monkeypatch):
    called = []
    monkeypatch.setattr(gov, "new_prices", lambda book, calls, call: ({}, []))
    monkeypatch.setattr(gov, "assess", lambda book, calls, prices: {"victims": []})
    monkeypatch.setattr(gfire, "borrow_lane", lambda p, ts: called.append(p) or (None, []))
    gov._borrow_prep(type("B", (), {"_call": None})(), {"key": QUEUE_TX, "eta": ETA, "calls": []})
    assert called == []

