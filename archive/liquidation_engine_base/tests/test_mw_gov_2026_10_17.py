"""MW-GOV (17.10.2026): сторож очереди TemporalGovernor и причина «разлок governance» — без сети."""
from __future__ import annotations

import time

import pytest
from eth_abi import encode
from eth_utils import keccak

import config
from analysis.moonwell_hf import AccountState, MarketState
from services.moonwell_book import COMPTROLLER, ORACLE, MoonwellBook
from tg import notifier
from workers import moonwell_gov as gov
from workers import moonwell_shot as shot
from workers import moonwell_tg as mwtg
from workers import moonwell_worker as mw

OTHER = "0x" + "bb" * 20
BORROWER = "0x" + "01" * 20
M_LOAN = "0x" + "10" * 20
M_COLL = "0x" + "20" * 20
FEED_OLD = "0x" + "f0" * 20
FEED_NEW = "0x" + "f1" * 20
EXEC_TX = "0x" + "ee" * 32
QUEUE_TX = "0x" + "aa" * 32


def _w(x) -> str:
    return format(int(x, 16) if isinstance(x, str) else int(x), "064x")


def _cf_call(m=M_COLL, cf=7 * 10 ** 17) -> bytes:
    return keccak(text="_setCollateralFactor(address,uint256)")[:4] + encode(["address", "uint256"], [m, cf])


def _feed_call(sym="WETH", feed=FEED_NEW) -> bytes:
    return keccak(text="setFeed(string,address)")[:4] + encode(["string", "address"], [sym, feed])


def _queue_log(calls, block=100, tx=QUEUE_TX):
    targets = [t for t, _ in calls]
    datas = [d for _, d in calls]
    data = encode(["address", "address[]", "uint256[]", "bytes[]"], [OTHER, targets, [0] * len(calls), datas])
    return {"address": gov.GOVERNOR, "topics": [gov.EV_QUEUE], "data": "0x" + data.hex(),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": hex(3)}


def _exec_log(target, data, block=200, idx=5, tx=EXEC_TX):
    return {"address": gov.GOVERNOR, "topics": [gov.EV_EXEC],
            "data": "0x" + encode(["address", "uint256", "bytes"], [target, 0, data]).hex(),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": hex(idx)}


def _liq_log(block=200, idx=5, tx=EXEC_TX, repay=1_000 * 10 ** 6):
    return {"address": M_LOAN, "topics": [shot.LIQUIDATE_BORROW_TOPIC],
            "data": "0x" + _w(OTHER) + _w(BORROWER) + _w(repay) + _w(M_COLL) + _w(5),
            "transactionHash": tx, "blockNumber": hex(block), "transactionIndex": hex(idx)}


def _chain_call(feeds: dict):
    def call(to, data, _block):
        if to == gov.GOVERNOR and data == gov.S_DELAY:
            return (86400).to_bytes(32, "big")
        if to in feeds:
            ans, dec = feeds[to]
            if data == gov.S_LATEST:
                return encode(["uint80", "int256", "uint256", "uint256", "uint80"], [1, ans, 0, 0, 1])
            if data == gov.S_DEC:
                return dec.to_bytes(32, "big")
        raise RuntimeError("unexpected call")
    return call


def _book(feeds=None) -> MoonwellBook:
    b = MoonwellBook(_chain_call(feeds or {}))
    # USDC 6 dec: price 1e30 = $1; WETH 18 dec: $2000; 10 WETH залога (CF 0.8 → $16k) под долг $15k: HF 1.067
    b.markets = {M_LOAN: MarketState(m=M_LOAN, symbol="USDC", decimals=6, price=10 ** 30, exchange_rate=2 * 10 ** 14,
                                     cash=10 ** 15),
                 M_COLL: MarketState(m=M_COLL, symbol="WETH", decimals=18, price=2000 * 10 ** 18,
                                     exchange_rate=2 * 10 ** 26, cf=8 * 10 ** 17, cash=10 ** 24)}
    b.close_factor, b.liquidation_incentive = 5 * 10 ** 17, 11 * 10 ** 17
    b.feeds = {M_COLL: FEED_OLD}
    b.accounts = {BORROWER: AccountState(a=BORROWER, assets_in=(M_LOAN, M_COLL), m_balance={M_COLL: 5 * 10 ** 10},
                                         borrow={M_LOAN: 15_000 * 10 ** 6})}
    return b


class _SyncThread:
    def __init__(self, target, args=(), **_k):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


@pytest.fixture
def sent(monkeypatch, tmp_path):
    out = []
    monkeypatch.setattr(notifier, "_enqueue", lambda text, chat_id=None: out.append(text))
    monkeypatch.setattr(config, "MOONWELL_TG", True)
    monkeypatch.setattr(config, "MOONWELL_GOV_WATCH", True)
    monkeypatch.setattr(config, "MOONWELL_GOV_SHADOW", False)   # тень — в test_mw_gov_shadow_2026_10_27
    monkeypatch.setattr(config, "MOONWELL_GOV_PENDING_PATH", str(tmp_path / "pending.json"))
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20)
    monkeypatch.setattr(gov.threading, "Thread", _SyncThread)
    notifier._mw_missed_borrower.clear()
    notifier._mw_missed_window[:] = [0.0, 0]
    notifier._mw_missed_held[:] = [0, 0.0]
    for x in (gov._pending, gov._exec_tx, mwtg._liqs, shot._entries, shot._skip_by_borrower):
        x.clear()
    gov._exec_follow.clear()
    gov._delay[0] = 0
    gov._loaded[0] = False
    return out


def test_extend_filter_adds_governor_and_topics(sent):
    flt = _book().log_filter()
    ext = gov.extend_filter(flt)
    assert ext["address"] == flt["address"] + [gov.GOVERNOR]
    assert ext["topics"][0][-2:] == [gov.EV_QUEUE, gov.EV_EXEC] and ext["topics"][0][:-2] == flt["topics"][0]


def test_extend_filter_off_is_unchanged(sent, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_WATCH", False)
    flt = _book().log_filter()
    assert gov.extend_filter(flt) == flt


def test_queued_cf_cut_pushes_victims_and_eta(sent):
    now = int(time.time())
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())], block=100),
                head=100, head_ts=now)
    p = gov.pending()
    assert len(p) == 1 and p[0]["eta"] == now + 86400 and p[0]["summary"] == "_setCollateralFactor"
    assert len(sent) == 1 and "В очереди governance" in sent[0]
    assert "CF WETH 0.80→0.70" in sent[0] and "Позиций под угрозой: 1" in sent[0]
    # repay = 0.5 × $15k = $7.5k; премия 7.5k × (1.1 × 0.97 − 1) = $502.5
    assert "премия ≈ $502" in sent[0] or "премия ≈ $503" in sent[0]


def test_queued_without_victims_still_pushes(sent):
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call(cf=79 * 10 ** 16))]),
                head=100, head_ts=int(time.time()))
    assert len(sent) == 1 and "Позиций под угрозой по книге: 0" in sent[0]


def test_queued_setfeed_uses_ratio_to_current_feed(sent):
    # новый фид −10% к текущему (разные decimals) → залог $14.4k < долг $15k
    b = _book({FEED_OLD: (2000 * 10 ** 8, 8), FEED_NEW: (1800 * 10 ** 18, 18)})
    mwtg.on_log(b, mw.WorkerState(), _queue_log([(ORACLE, _feed_call())]), head=100, head_ts=int(time.time()))
    assert "⚠️ WETH: цена -10.00%" in sent[0] and "Позиций под угрозой: 1" in sent[0]


def test_old_executed_proposal_in_catchup_not_pushed(sent):
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())]),
                head=100, head_ts=int(time.time()) - 3 * 86400)
    assert sent == [] and len(gov.pending()) == 1


def test_exec_clears_pending_and_same_tx_liquidation_gets_governance_reason(sent):
    b = _book()
    st = mw.WorkerState()
    now = int(time.time())
    mwtg.on_log(b, st, _queue_log([(COMPTROLLER, _cf_call())]), head=100, head_ts=now)
    sent.clear()
    mwtg.on_log(b, st, _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=now)
    assert gov.pending() == []
    rec = mwtg.on_log(b, st, _liq_log(), head=200, head_ts=now)
    assert rec["why"] == "разлок governance: исполнение в той же tx (_setCollateralFactor)" and rec["gov"]
    assert len(sent) == 1 and "разлок governance" in sent[0]


def test_same_block_backrun_gets_block_reason(sent):
    b = _book()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=1)
    rec = mwtg.on_log(b, mw.WorkerState(), _liq_log(idx=9, tx="0x" + "99" * 32), head=200, head_ts=1)
    assert rec["why"].startswith("разлок governance: исполнение в tx #5 этого блока")


def test_after_setfeed_annotates_reason(sent):
    b = _book()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(ORACLE, _feed_call()), head=200, head_ts=1)
    rec = mwtg.on_log(b, mw.WorkerState(), _liq_log(block=203, tx="0x" + "99" * 32), head=203, head_ts=1)
    assert rec["why"].endswith(" · +3 бл. после governance setFeed") and rec["gov"]
    far = mwtg.on_log(b, mw.WorkerState(), _liq_log(block=260, tx="0x" + "98" * 32), head=260, head_ts=1)
    assert "governance" not in far["why"] and not far["gov"]


def test_off_flag_keeps_old_reason(sent, monkeypatch):
    b = _book()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=1)
    monkeypatch.setattr(config, "MOONWELL_GOV_WATCH", False)
    rec = mwtg.on_log(b, mw.WorkerState(), _liq_log(), head=200, head_ts=1)
    assert rec["why"].startswith("в книге, HF=") and not rec["gov"]


def test_tick_reminds_once_before_eta_and_summarizes_execution(sent):
    b = _book()
    now = int(time.time())
    mwtg.on_log(b, mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())]), head=100, head_ts=now - 86400 + 600)
    sent.clear()
    gov.tick(b, 100, mwtg.liquidations)
    gov.tick(b, 100, mwtg.liquidations)
    assert len(sent) == 1 and "Скоро исполнение governance" in sent[0]
    sent.clear()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=now)
    mwtg.on_log(b, mw.WorkerState(), _liq_log(), head=200, head_ts=now)
    sent.clear()
    gov.tick(b, 229, mwtg.liquidations)
    assert sent == []
    gov.tick(b, 230, mwtg.liquidations)
    assert len(sent) == 1 and "Исполнено governance" in sent[0] and "в той же tx: 1" in sent[0]


def test_pending_survives_restart(sent):
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())]), head=100, head_ts=int(time.time()))
    gov._pending.clear()
    gov._loaded[0] = False
    gov.tick(_book(), 100, mwtg.liquidations)
    assert len(gov.pending()) == 1


def test_run_once_reads_governor_logs_from_same_cursor(sent, monkeypatch):
    b = _book()
    monkeypatch.setattr(b, "tick", lambda block="latest": (200, int(time.time())))
    monkeypatch.setattr(b, "refresh", lambda *a, **k: 0)
    seen = []

    def reader(frm, to, flt):
        seen.append(flt)
        return [_exec_log(COMPTROLLER, _cf_call(), block=200), _liq_log(block=200)]

    st = mw.WorkerState(last_log_block=199)
    mw.run_once(b, mw.MoonwellFeeds.__new__(mw.MoonwellFeeds), state=st, log_reader=reader)
    assert gov.GOVERNOR in seen[0]["address"]
    assert mwtg.liquidations()[-1]["why"].startswith("разлок governance: исполнение в той же tx")
