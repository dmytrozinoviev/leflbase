"""MW-GOV-FIRE (27.10.2026): путь 8, вариант Б — пачка executeAndLiquidate в блок ETA, ставка по балансу полосы."""
from __future__ import annotations

import time

import pytest
from eth_abi import decode
from eth_account import Account

import config
from cache import gas_cache
from cache import operator_pool as op_pool
from services.moonwell_book import COMPTROLLER
from tests.test_mw_gov_2026_10_17 import (BORROWER, M_COLL, M_LOAN, QUEUE_TX, _book, _cf_call, _exec_log,
                                          _queue_log, sent)  # noqa: F401 — фикстура
from workers import moonwell_gov as gov
from workers import moonwell_gov_fire as gfire
from workers import moonwell_gov_shadow as sh
from workers import moonwell_shot as shot
from workers import moonwell_tg as mwtg
from workers import sniper_broadcast as sb
from workers import moonwell_worker as mw

V2 = "0x" + "c2" * 20
OP = Account.create()
EXEC_TYPES = ["bytes", "uint256",
              "(address,address,address,uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])[]"]


def _shot(b, est, gas=1_000_000, repay=7_500 * 10 ** 6):
    pair = {"m_loan": M_LOAN, "m_coll": M_COLL, "coll_sym": "WETH", "loan_sym": "USDC", "p_loan": 10 ** 30}
    return {"borrower": b, "pair": pair, "min_profit": 500_000,
            "plan": {"repay": repay, "redeem": 1, "legs": [], "gas": gas, "est_usd": est, "out": 0, "gas_usd": 0}}


def test_encode_exec_roundtrip():
    raw = gfire.encode_exec(b"\x01vaa", 123, [_shot(BORROWER, 10.0)], _book().markets)
    assert raw[:4] == gfire.S_EXEC
    vaa, deadline, rows = decode(EXEC_TYPES, raw[4:])
    assert vaa == b"\x01vaa" and deadline == 123
    assert rows[0][:5] == (M_LOAN, M_COLL, BORROWER, 7_500 * 10 ** 6, 500_000) and rows[0][5] == ()


def test_fees_take_lane_balance_with_cost_cap(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_FIRE_COST_PCT", 0.5)          # GBL: дефолт стал 0.8 — формула та же
    # 0.005 ETH на 4M газа → maxFee = 0.95 × 0.005e18 / 4M ≈ 1.19 gwei; оценка $169 × 0.5 при ETH $2600 не режет
    f = gfire._fees(4_000_000, 5 * 10 ** 15, 169.0, 2600.0)
    assert f["type"] == 2 and abs(f["maxFeePerGas"] - 1_187_500_000) <= 1
    assert f["maxPriorityFeePerGas"] == f["maxFeePerGas"] - int(config.BASE_MIN_GAS_PRICE_WEI)
    # мелкое событие: $1 × 0.5 / 4M газа → tip ≈ 0.048 gwei
    small = gfire._fees(4_000_000, 5 * 10 ** 15, 1.0, 2600.0)
    assert small["maxPriorityFeePerGas"] == int(0.5 / 2600 * 1e18 / 4_000_000)
    assert gfire._fees(4_000_000, 10 ** 9, 169.0, 2600.0) is None               # баланс не тянет минимум


def test_pack_respects_gas_cap_and_drops_unprofitable(monkeypatch):
    monkeypatch.setattr(gas_cache, "get_base_fee_wei", lambda: 10 ** 7)
    monkeypatch.setattr(config, "MOONWELL_GOV_FIRE_GAS_CAP", 6_000_000)
    shots = [_shot("0x" + "01" * 20, 160.0, 2_000_000), _shot("0x" + "02" * 20, 5.0, 2_000_000),
             _shot("0x" + "03" * 20, 0.01, 500_000)]
    sel, limit, fees = gfire._pack(shots, 5 * 10 ** 15, 2600.0)
    # 1.5M + 2M + 2M = 5.5M × 1.2 > 6M → только первая; пыль 0.01$ при ставке ~0.8 gwei выпадает
    assert [s["borrower"] for s in sel] == ["0x" + "01" * 20] and limit == int(3_500_000 * 1.2)
    assert fees["maxFeePerGas"] == int(5 * 10 ** 15 * 0.95 / limit)


@pytest.fixture
def lane(monkeypatch):
    fired = []
    monkeypatch.setattr(config, "MOONWELL_GOV_FIRE", True)
    monkeypatch.setattr(config, "MOONWELL_GOV_CONTRACT", V2)
    monkeypatch.setattr(config, "MOONWELL_GOV_BORROW", False)        # GBL — свои тесты
    monkeypatch.setattr(config, "MOONWELL_ENABLED", "live")
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20)
    monkeypatch.setattr(shot, "_lanes", lambda: [OP])
    monkeypatch.setattr(op_pool, "get_balance_wei", lambda a, *k: 5 * 10 ** 15)
    monkeypatch.setattr(op_pool, "allocate_nonce_for", lambda op: 7)
    monkeypatch.setattr(op_pool, "reset_nonce_for", lambda op, n: None)
    monkeypatch.setattr(gas_cache, "get_base_fee_wei", lambda: 10 ** 7)
    monkeypatch.setattr(shot, "_eth_usd", lambda m: 2600.0)
    monkeypatch.setattr(sb, "_hot_loop", object())
    monkeypatch.setattr(shot, "fire_at", lambda e: e)
    monkeypatch.setattr(gfire.asyncio if hasattr(gfire, "asyncio") else __import__("asyncio"),
                        "run_coroutine_threadsafe", lambda e, loop: fired.append(e))
    monkeypatch.setattr(shot, "best_plan", lambda pairs, markets, **k: (_shot(BORROWER, 160.0)["plan"], pairs[0], None))
    monkeypatch.setattr(sh, "ensure_vaa", lambda p: b"\x01vaa")
    monkeypatch.setattr(sh, "ready", lambda: False)                      # вердикт тени — fail-open
    shot._entries.clear()
    gov._fire_armed.clear()
    yield fired
    shot._entries.clear()
    gov._fire_armed.clear()


def test_fire_signs_batch_to_v2_at_eta_block(lane):
    b = _book()
    p = {"key": QUEUE_TX, "eta": 1793051417, "vaa": "0x01"}
    victims = [{"a": BORROWER}]
    e = gfire.fire(b, p, victims, {})
    assert e is not None and lane == [e] and e["status"] == "signed" and e["kind"] == "gov"
    assert e["n_target"] == 53131035 and e["t_send"] == 1793051417 - 2.0
    import rlp
    raw = e["raw_tx"]
    assert raw[0] == 2                                                   # type-2: chainId, nonce, tip, maxFee, gas, to…
    f = rlp.decode(raw[1:])
    nonce, max_fee, gas, to, data = (int.from_bytes(f[1], "big"), int.from_bytes(f[3], "big"),
                                     int.from_bytes(f[4], "big"), f[5], f[7])
    assert "0x" + to.hex() == V2 and nonce == 7 and data[:4] == gfire.S_EXEC
    _vaa, deadline, rows = decode(EXEC_TYPES, data[4:])
    assert deadline == 1793051417 + 4 and rows[0][2] == BORROWER
    assert max_fee == int(5 * 10 ** 15 * 0.95 / gas) and e in shot._entries


def test_fire_skips_when_lane_too_thin(lane, monkeypatch):
    monkeypatch.setattr(op_pool, "get_balance_wei", lambda a, *k: 10 ** 9)
    assert gfire.fire(_book(), {"key": QUEUE_TX, "eta": 1793051417}, [{"a": BORROWER}], {}) is None and lane == []


def test_watcher_arms_fire_before_eta_and_reports_in_summary(sent, lane, monkeypatch):
    monkeypatch.setattr(gov.threading, "Timer", lambda delay, fn, args=(): type(
        "T", (), {"start": lambda self: fn(*args), "daemon": True, "name": ""})())
    b = _book()
    now = int(time.time())
    mwtg.on_log(b, mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())], block=100),
                head=100, head_ts=now - 86400 + 60)
    gov.tick(b, 100, mwtg.liquidations)
    p = gov.pending()[0]
    assert p["fire"]["shots"] == 1 and len(lane) == 1
    gov.tick(b, 100, mwtg.liquidations)
    assert len(lane) == 1                                                  # повторно не взводится
    sent.clear()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=now)
    sent.clear()
    gov.tick(b, 230, mwtg.liquidations)
    assert "Б: наш tx" in sent[0] and "пачка 1" in sent[0]


def test_fire_off_without_contract(lane, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_CONTRACT", "")
    assert not gfire.enabled()
