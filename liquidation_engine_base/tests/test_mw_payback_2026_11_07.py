"""MPB (07.11): Moonwell — выстрел/звено MVT подписывается, только если прибыль без газа ≥ 1.2 × ожидаемого газа
при своей ставке."""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from eth_account import Account

import config
from cache import gas_cache
from cache import operator_pool as op_pool
from workers import moonwell_shot as shot
from workers import mw_vt
from workers import sniper_broadcast as sb


def test_payback_math(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 1.2)
    # 1.5M газа × (0.006 + 2) gwei × $2233 ≈ $6.72; ×1.2 ≈ $8.06
    ok, cost = shot.payback(8.5, 1_500_000, 2_000_000_000, 6_000_000, 2233.0)
    assert ok and abs(cost - 1.5e6 * 2.006e9 / 1e18 * 2233) < 1e-6
    assert not shot.payback(7.5, 1_500_000, 2_000_000_000, 6_000_000, 2233.0)[0]
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 0.0)
    assert shot.payback(0.01, 1_500_000, 2_000_000_000, 6_000_000, 2233.0)[0]          # выкл.
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 1.2)
    assert shot.payback(0.01, 1_500_000, 2_000_000_000, 6_000_000, 0.0)[0]             # нет цены ETH — не режем


@pytest.fixture
def _signing(monkeypatch):
    shot._entries.clear()
    shot._skips.clear()
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0xCA3709983d581ac5DA87770E2d1bc4A43385CC11")
    monkeypatch.setattr(sb, "_hot_loop", object())
    monkeypatch.setattr(shot.asyncio, "run_coroutine_threadsafe", lambda coro, _loop: coro.close())
    acct = Account.create()
    op_pool.register(acct, 0)
    op_pool.set_balance_wei(acct.address, 10 ** 17)
    monkeypatch.setattr(gas_cache, "get_fire_fee_params_wei",
                        lambda *a, **k: {"maxPriorityFeePerGas": 5 * 10 ** 9, "maxFeePerGas": 6 * 10 ** 9})
    monkeypatch.setattr(shot, "_base_wei_now", lambda: 6_000_000)
    monkeypatch.setattr(shot, "_eth_usd_now", lambda: 2233.0)
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 1.2)
    yield acct
    shot._entries.clear()


def _sign(acct, est, borrower):
    pl = {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": 1_500_000, "gas_usd": 0.0, "est_usd": est}
    with patch.object(shot, "_lanes", return_value=[acct]):
        return shot._sign_series({"borrower": borrower, "pair": {"coll_sym": "AERO", "loan_sym": "USDC"},
                                  "hf": 0.99}, pl, b"\x00", 2_000_000, [time.time()], "ocr2", 100, ("agg", 1), "head")


def test_shot_below_gas_is_not_signed_and_nonce_returned(_signing):
    acct = _signing
    # газ при 5 gwei: 1.5M × 5.006 gwei × $2233 ≈ $16.77 → порог ≈ $20.1
    n0 = op_pool.peek_nonce(acct.address) if hasattr(op_pool, "peek_nonce") else None
    assert _sign(acct, 4.0, "0x" + "a1" * 20) == []
    assert shot._skips.get("gas_payback") == 1
    if n0 is not None:
        assert op_pool.peek_nonce(acct.address) == n0
    assert len(_sign(acct, 25.0, "0x" + "a2" * 20)) == 1


def _item(value, exp_gas=1_500_000, b="11"):
    return {"borrower": "0x" + b * 20, "thr": 1, "value": value, "gas": int(exp_gas * 1.3), "exp_gas": exp_gas,
            "pair": "AERO/USDC", "usd_raw": 10 ** 6, "calldata": b"\x00", "m_loan": "0x" + "cc" * 20}


def test_mvt_chain_skips_unprofitable_link_without_nonce_hole(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 1.2)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    acct = Account.create()
    op_pool.register(acct, 7)
    plan = {"agg": "0xagg", "asset": "AERO", "value": 0.0,
            "items": [_item(30.0, b="11"), _item(0.5, b="22"), _item(25.0, b="33")]}
    monkeypatch.setattr(mw_vt, "scan", lambda only_agg=None: plan)
    monkeypatch.setattr(mw_vt, "layout", lambda agg: (1, 2))
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 10)
    monkeypatch.setattr(mw_vt, "_rpc", lambda m, p: hex(10 ** 18))
    monkeypatch.setattr(mw_vt, "_principals", lambda items: {it["borrower"]: 10 ** 9 for it in items})   # MVG
    monkeypatch.setattr(mw_vt, "_base_wei", lambda: 6_000_000)
    monkeypatch.setattr(mw_vt, "_eth_usd", lambda: 2233.0)
    monkeypatch.setattr(mw_vt, "_day_ok", lambda: True)
    monkeypatch.setattr(mw_vt, "predicates", lambda *a: [])
    monkeypatch.setattr(mw_vt, "want_tip_gwei", lambda v, g, e: 1.0)       # 1 gwei: газ ≈ $3.37, порог ≈ $4.04
    sent = []
    monkeypatch.setattr(mw_vt, "_sign_send",
                        lambda acct, nonce, it, preds, tip, base, fee_floor=0: (sent.append((nonce, it["value"])) or
                                                                               (True, "0xh%d" % nonce, 10 ** 9)))
    from services import base_time as _bt
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 100)
    mw_vt._chain.clear()
    assert mw_vt.place_new(acct)
    assert sent == [(7, 30.0), (8, 25.0)]                 # $0.5 пропущен, nonce подряд
    mw_vt._chain.clear()


def test_mvt_replace_stops_when_bump_outgrows_value(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAYBACK_MULT", 1.2)
    it = _item(5.0)
    assert mw_vt._payback_ok(it, 1 * 10 ** 9, 6_000_000, 2233.0, "replace")       # ≈$4.04 ≤ $5
    assert not mw_vt._payback_ok(it, 2 * 10 ** 9, 6_000_000, 2233.0, "replace")   # ≈$8.06 > $5
