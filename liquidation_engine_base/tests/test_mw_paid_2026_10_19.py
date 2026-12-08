"""MW-PAID (19.10.2026) — платный разлок OCR2-обёртки сами, в блоке transmit
(docs/2026-10_MOONWELL/2026-10-19_MW_PAID.md). Контракт — форк-тесты foundry/MoonwellLiquidatorV3.fork.t.sol."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from eth_abi import decode

import config
from analysis.moonwell_hf import EXP
from services import receipt_collector as rc
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC
from workers import moonwell_shot as shot
from workers import moonwell_tg as mtg
from workers import moonwell_worker as mw

WRAPPER = "0x3623c921bfd9d7e9d88e5cbb436b68be2c2bc0b7"
M_AERO = "0x73902f619ceb9b31fd8efecf435cbdf89e369ba6"
M_USDC = "0xedc817a28e8b93b03976fbd4a3ddbc9f7d176c22"
BORROWER = "0xffa4a22bf68deac078236c382e30e7e715b30200"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    shot._entries.clear()
    shot._skips.clear()
    monkeypatch.setattr(config, "moonwell_mode", lambda: "shadow")
    monkeypatch.setattr(config, "MOONWELL_PAID_MIN_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_PAID_FEE_BPS", 3000)
    monkeypatch.setattr(config, "MOONWELL_PAID_GAS_EXTRA", 250_000)
    monkeypatch.setattr(config, "MOONWELL_MIN_PROFIT_USD", 0.5)
    yield
    shot._entries.clear()


def _pair(m_coll=M_AERO, repay_usd=100.0, redeem_usd=106.7):
    return {"m_loan": M_AERO, "m_coll": m_coll, "coll_sym": "AERO", "loan_sym": "AERO",
            "quote": {"repay": 10 ** 20, "redeem": 10 ** 21, "seize": 1}, "repay_usd": repay_usd,
            "redeem_usd": redeem_usd, "gross_usd": redeem_usd - repay_usd, "p_loan": EXP * 10 ** 0}


def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets={}, liquidation_incentive=int(1.10 * EXP))


def _pl(est, gas=1_000_000, gas_usd=0.10):
    return {"repay": 10 ** 20, "redeem": 10 ** 21, "legs": [], "out": 1.0, "gas": gas, "gas_usd": gas_usd,
            "est_usd": est}


# ── доля обёртки ─────────────────────────────────────────────────────────────

def test_paid_pair_keeps_repay_plus_30pct_of_surplus():
    p = shot.paid_pair(_pair(repay_usd=100.0, redeem_usd=106.7))
    assert p["redeem_usd"] == pytest.approx(100.0 + 6.7 * 0.3)
    assert p["gross_usd"] == pytest.approx(2.01)
    assert p["quote"]["redeem"] == int(10 ** 21 * p["redeem_usd"] / 106.7)
    assert p["quote"]["repay"] == 10 ** 20 and p["paid"]


def test_paid_pair_underwater_collateral_all_to_liquidator():
    p = shot.paid_pair(_pair(repay_usd=100.0, redeem_usd=90.0))
    assert p["redeem_usd"] == 90.0 and p["quote"]["redeem"] == 10 ** 21


# ── calldata ─────────────────────────────────────────────────────────────────

def test_encode_liquidate_paid_carries_wrapper_and_legs():
    legs = [{"amount": 7, "hops": [("0x" + "11" * 20, "AERO", "USDC", "v3")]}]
    with patch.object(shot, "_token_addr", return_value="0x" + "22" * 20):
        raw = shot.encode_liquidate_paid(M_USDC, M_AERO, BORROWER, 123, 4, 5, WRAPPER, legs, {})
        plain = shot.encode_liquidate(M_USDC, M_AERO, BORROWER, 123, 4, 5, legs, {})
    assert raw[:4] == shot.LIQUIDATE_PAID_SELECTOR != plain[:4]
    a = decode(["address", "address", "address", "uint256", "uint256", "uint256", "address",
                "(uint256,(uint8,address,address,bytes)[])[]"], raw[4:])
    b = decode(["address", "address", "address", "uint256", "uint256", "uint256",
                "(uint256,(uint8,address,address,bytes)[])[]"], plain[4:])
    assert a[6] == WRAPPER and a[:6] == b[:6] and a[7] == b[6]


def test_selector_matches_contract_signature():
    from eth_utils import keccak
    sig = "liquidatePaid(address,address,address,uint256,uint256,uint256,address,(uint256,(uint8,address,address,bytes)[])[])"
    assert shot.LIQUIDATE_PAID_SELECTOR == keccak(text=sig)[:4]


# ── arm_paid: сейчас или N* ──────────────────────────────────────────────────

def _arm_paid(monkeypatch, est, *, m_coll=M_AERO, wrappers=None):
    calls = []

    def fake_plan(pair, _m):
        calls.append(pair)
        return _pl(est)
    monkeypatch.setattr(shot, "plan", fake_plan)
    monkeypatch.setattr(shot, "encode_liquidate", lambda *a, **k: b"\x01" * 4)
    monkeypatch.setattr(shot, "encode_liquidate_paid", lambda *a, **k: b"\x02" * 4)
    t_sends = [time.time() + 9]
    got = shot.arm_paid({"borrower": BORROWER, "pair": _pair(m_coll=m_coll), "hf": 0.99}, _book(),
                        wrappers={M_AERO: WRAPPER} if wrappers is None else wrappers,
                        t_sends=t_sends, ts_target=int(time.time()) + 10, n_target=100, round_key=("agg", 1))
    return got, t_sends, calls


def test_arm_paid_fires_now_when_estimate_clears_threshold(monkeypatch, capsys):
    got, t_sends, calls = _arm_paid(monkeypatch, est=40.0)
    assert len(got) == 1 and got[0]["kind"] == "paid" and got[0]["calldata"] == b"\x02" * 4
    assert got[0]["t_sends"][0] <= time.time() < t_sends[0]          # сейчас, не к N*
    assert calls[0]["paid"]                                           # план по доле обёртки
    # газ обёртки списан из оценки: 0.10 × 250k / 1M = $0.025
    assert got[0]["plan"]["est_usd"] == pytest.approx(40.0 - 0.025)
    assert got[0]["plan"]["gas"] == 1_250_000
    assert f"wrapper={WRAPPER[:10]}" in capsys.readouterr().out


def test_arm_paid_below_threshold_waits_for_n_star(monkeypatch, capsys):
    got, t_sends, _ = _arm_paid(monkeypatch, est=1.39)
    assert len(got) == 1 and got[0]["kind"] == "ocr2" and got[0]["calldata"] == b"\x01" * 4
    assert got[0]["t_sends"] == t_sends
    assert "paid skip" in capsys.readouterr().out


def test_arm_paid_collateral_not_on_round_wrapper_waits_for_n_star(monkeypatch):
    got, t_sends, calls = _arm_paid(monkeypatch, est=500.0, m_coll=M_USDC)
    assert got[0]["kind"] == "ocr2" and got[0]["t_sends"] == t_sends
    assert not any(c.get("paid") for c in calls)


# ── воркер ───────────────────────────────────────────────────────────────────

def _round(monkeypatch, paid_on):
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", paid_on)
    monkeypatch.setattr(config, "MOONWELL_DUAL_WRAPPER", False)
    book = SimpleNamespace(_lock=threading.Lock(), markets_block=100, markets_ts=1_700_000_000)
    fis = [SimpleNamespace(delay=10, m=M_AERO, feed=WRAPPER, klass="ocr2_wrapper"),
           SimpleNamespace(delay=10, m=M_USDC, feed="0x" + "33" * 20, klass="composite")]
    feeds = SimpleNamespace(markets_of=lambda _agg: fis, pending_prices=lambda _agg, _answer: {M_AERO: 1})
    log = {"address": "0x" + "44" * 20,
           "topics": [ANSWER_UPDATED_TOPIC,
                      "0x" + (5).to_bytes(32, "big").hex(), "0x" + (7).to_bytes(32, "big").hex()],
           "data": "0x" + (1_700_000_000).to_bytes(32, "big").hex(), "blockNumber": 99}
    cand = {"borrower": BORROWER, "pair": {"gross_usd": 50.0}, "hf": 0.99}
    with patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._arm_round(book, feeds, log, now=1_700_000_001)
    return submit


def test_round_with_flag_submits_arm_paid_with_ocr2_wrappers_only(monkeypatch):
    submit = _round(monkeypatch, True)
    fn, *_ = submit.call_args.args
    assert fn is shot.arm_paid
    assert submit.call_args.kwargs["wrappers"] == {M_AERO: WRAPPER}


def test_round_without_flag_is_previous_behaviour(monkeypatch):
    submit = _round(monkeypatch, False)
    assert submit.call_args.args[0] is shot.arm and submit.call_args.kwargs["kind"] == "ocr2"


# ── квитанции, TG, сверка ────────────────────────────────────────────────────

def test_receipt_skip_8_is_competitor():
    cat, why = rc._MW_SKIP_CATEGORY[8]
    assert cat == "competitor" and "paid unlock failed" in why


def _lb_log(liquidator, tx):
    words = [liquidator[2:].rjust(64, "0"), BORROWER[2:].rjust(64, "0"), (27 * 10 ** 18).to_bytes(32, "big").hex(),
             M_AERO[2:].rjust(64, "0"), (10 ** 11).to_bytes(32, "big").hex()]
    return {"address": M_AERO, "topics": [shot.LIQUIDATE_BORROW_TOPIC], "data": "0x" + "".join(words),
            "transactionHash": tx, "blockNumber": 52784222, "transactionIndex": 92}


def test_tg_wrapper_liquidation_is_paid_and_ours_by_tx_hash(monkeypatch, capsys):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20)
    monkeypatch.setattr(mtg, "_tg_on", lambda: False)
    mk = SimpleNamespace(symbol="AERO", price=EXP, protocol_seize_share=3 * 10 ** 16)
    book = SimpleNamespace(markets={M_AERO: mk}, liquidation_incentive=int(1.10 * EXP), feeds={M_AERO: WRAPPER})
    state = mw.WorkerState()
    with patch.object(mtg, "_why", return_value="в книге"):
        foreign = mtg.on_log(book, state, _lb_log(WRAPPER, "0x" + "bb" * 32), head=52784222, head_ts=0)
    assert foreign["paid"] and not foreign["ours"]
    assert "(платный, обёртка)" in capsys.readouterr().out
    shot._entries.append({"tx_hash": "0x" + "cc" * 32, "borrower": BORROWER, "t_armed": time.time()})
    mine = mtg.on_log(book, state, _lb_log(WRAPPER, "0x" + "cc" * 32), head=52784222, head_ts=0)
    assert mine["paid"] and mine["ours"]


def test_verify_counts_our_paid_tx_as_ours():
    rows = shot.verify_rows({"n_star": 52784227, "cands": [{"borrower": BORROWER, "tx_hashes": ["0x" + "cc" * 32]}]},
                            [_lb_log(WRAPPER, "0x" + "cc" * 32)], {"0x" + "cc" * 32: (52784222, 92, 1)})
    assert rows[0]["won"] and rows[0]["winners"][0]["ours"] and rows[0]["winners"][0]["dn"] == -5
