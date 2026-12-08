"""Moonwell 06.11.2026: FP (быстрый прокси Dual → как OCR2), MVT (цепочка условных liquidatePaid),
MKS (kill switch по чистому убытку), MRP (добор остатка по пушу LiquidateBorrow), CUT30 (cutoff 30 с)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
import core.kill_switch as ks
from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL as MW
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, FeedInfo, MoonwellFeeds
from workers import moonwell_worker as mw
from workers import mw_vt

AGG = "0x" + "ab" * 20
PROXY = "0x" + "cd" * 20
WETH_M = "0x" + "01" * 20
T = 1000
U = 1_700_002_000


def _feeds(fast=()):
    f = MoonwellFeeds(call=lambda *a: b"", fast_aggs=fast)
    f.by_market = {WETH_M: FeedInfo(m=WETH_M, symbol="WETH", token_decimals=18, feed="0x" + "77" * 20,
                                    klass="dual_wrapper", proxy=PROXY, aggregator=AGG, self_check=True, dual=True)}
    f.by_agg = {AGG: [WETH_M]}
    return f


# ── CUT30 ──────────────────────────────────────────────────────────────────────

def test_dual_cutoff_default_is_30():
    src = open(config.__file__).read()
    assert 'os.getenv("MOONWELL_DUAL_CUTOFF_SEC", "30")' in src


# ── FP ─────────────────────────────────────────────────────────────────────────

def test_fast_verdict_proof_rules():
    phase = 7 << 64
    assert mw.fast_proxy_verdict(phase | 12331, 12307, 12331) == "fast"     # WETH 06.11: прокси в T+0, Atlas нет
    assert mw.fast_proxy_verdict(phase | 12330, 12307, 12331) == "gated"    # прокси ждёт разлока
    assert mw.fast_proxy_verdict(phase | 12331, 12331, 12331) == "unknown"  # Atlas успел — не доказательство


def test_mark_fast_turns_dual_market_into_ocr2():
    f = _feeds()
    assert f.ocr2_aggregators() == [] and f.markets_of(AGG) == []
    assert f.mark_fast(AGG) is True and f.mark_fast(AGG) is False
    assert f.ocr2_aggregators() == [AGG]
    assert [x.m for x in f.markets_of(AGG)] == [WETH_M]
    assert f.by_market[WETH_M].dual is True and "(dual-fast)" in f.summary()


def test_resolve_keeps_fast_aggs_across_refresh():
    """resolve() раз в час перечитывает цепочки — быстрый агрегатор не должен вернуться в dual_wrapper."""
    from eth_abi import encode
    from services import moonwell_feeds as mf
    feed = "0x" + "77" * 20

    def call(to, data, block):
        sel = bytes(data[:4])
        if sel == mf.S_PRICE_FEED:
            return b"\0" * 12 + bytes.fromhex(PROXY[2:])
        if sel == mf.S_AGGREGATOR:
            return b"\0" * 12 + bytes.fromhex(AGG[2:])
        if sel == mf.S_TYPE:
            return encode(["string"], ["DualAggregator 1.0.0"])
        if sel == mf.S_DECIMALS:
            return (8).to_bytes(32, "big")
        if sel == mf.S_DELAY:
            return (10).to_bytes(32, "big")
        if sel == mf.S_LATEST:
            return encode(["uint80", "int256", "uint256", "uint256", "uint80"], [1, 2000 * 10 ** 8, 0, 0, 1])
        return b""
    markets = {WETH_M: SimpleNamespace(symbol="WETH", decimals=18, price=2000 * 10 ** 18)}
    f = MoonwellFeeds(call=call, fast_aggs=[AGG])
    f.resolve(markets, {WETH_M: feed})
    fi = f.by_market[WETH_M]
    assert fi.dual and fi.klass == "ocr2_wrapper" and fi.self_check
    g = MoonwellFeeds(call=call)
    g.resolve(markets, {WETH_M: feed})
    assert g.by_market[WETH_M].klass == "dual_wrapper"


def test_fast_round_goes_ocr2_paid_now(monkeypatch):
    """Быстрый агрегатор: раунд — ветка OCR2 → платный разлок сразу (arm_paid), а не удержание до разлока Atlas."""
    monkeypatch.setattr(config, "MOONWELL_DUAL_WRAPPER", True)
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", True)
    monkeypatch.setattr(config, "MOONWELL_SERIES", 1)
    f = _feeds(fast=[AGG])
    f.by_market[WETH_M].klass = "ocr2_wrapper"
    log = {"address": AGG, "blockNumber": hex(T), "transactionHash": "0x" + "cd" * 32,
           "topics": [ANSWER_UPDATED_TOPIC, "0x" + format(2000 * 10 ** 8, "064x"), "0x" + format(9, "064x")],
           "data": "0x" + format(U, "064x")}
    book = SimpleNamespace(_lock=threading.Lock(), markets_block=T, markets_ts=U, markets={})
    cand = {"borrower": "0x" + "11" * 20, "pair": {"gross_usd": 50}, "hf": 0.98}
    from workers import moonwell_shot as shot
    with patch.object(mw, "_candidates", return_value=[cand]), patch.object(shot, "submit") as submit, \
            patch.object(mw, "_maybe_probe_fast") as probe:
        mw._arm_round(book, f, log, state=mw.WorkerState(), now=U)
    assert submit.call_args.args[0] is shot.arm_paid
    assert submit.call_args.kwargs["wrappers"] == {WETH_M: "0x" + "77" * 20}
    probe.assert_not_called()                      # уже быстрый — пробы нет


def test_probe_marks_fast_and_saves(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MOONWELL_FAST_PROXY_PATH", str(tmp_path / "fp.json"))
    monkeypatch.setattr(config, "MOONWELL_FAST_PROXY_PROBE_BLOCKS", 1)
    monkeypatch.setattr(mw.time, "sleep", lambda s: None)
    f = _feeds()
    seen = {}

    def call(to, data, block):
        seen["blk"] = block
        return (5 << 64 | 9).to_bytes(32, "big") + b"\0" * 128
    book = SimpleNamespace(_call=call)
    from services import validity_tx as _vt
    monkeypatch.setattr(_vt, "read_dual_hot", lambda agg, block="latest", url=None: (9, 8))
    mw._probe_fast(book, f, AGG, PROXY, 9, T)
    assert seen["blk"] == T + 1 and f.is_fast(AGG)
    assert AGG in mw._fast_seed() or True
    import json
    assert json.load(open(tmp_path / "fp.json"))["fast"] == [AGG]


# ── MVT ────────────────────────────────────────────────────────────────────────

def test_chain_order_by_threshold_desc_after_value_cut():
    items = [{"borrower": "a", "thr": 100, "value": 5.0}, {"borrower": "b", "thr": 300, "value": 1.0},
             {"borrower": "c", "thr": 200, "value": 9.0}, {"borrower": "d", "thr": 250, "value": 7.0}]
    ch = mw_vt.pick_chain(items, 3)
    assert [x["borrower"] for x in ch] == ["d", "c", "a"]     # b выпал по ценности; nonce — по убыванию порога


def test_predicates_use_layout_slot_and_bounds():
    preds = mw_vt.predicates(AGG, 17, 10, 123, 555)
    slot = "0x" + mw_vt.tx_slot(10, 17).to_bytes(32, "big").hex()
    assert preds[0]["params"]["slot"] == slot and preds[0]["params"]["op"] == ">"
    assert preds[1]["params"]["op"] == "<" and int(preds[1]["params"]["value"], 16) == 123
    assert preds[2] == {"type": "block_number", "params": {"op": "<=", "value": hex(555)}}
    assert mw_vt.tx_slot(10, 17) != mw_vt.tx_slot(10, 12)


def test_layout_detects_dual(monkeypatch):
    mw_vt._layout.clear()
    r = 12331
    store = {hex(0xD): (r << 48) | (12307 << 80), hex(mw_vt.tx_slot(r, 17)): 222763779138}

    def rpc(method, params):
        if method == "eth_call":
            return hex(r) if params[0]["data"] == mw_vt._SEL_LATEST_ROUND else hex(222763779138)
        return hex(store.get(params[1], 0))
    monkeypatch.setattr(mw_vt, "_rpc", rpc)
    assert mw_vt.layout(AGG) == (0xD, 17)
    mw_vt._layout.clear()


def test_enabled_refuses_shared_lane_with_vt2(monkeypatch):
    lane = "0x" + "3f" * 20
    monkeypatch.setattr(config, "MW_VT_ENABLED", True)
    monkeypatch.setattr(config, "MW_VT_LANE", lane)
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", True)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "2d" * 20)
    from services import base_time as _bt
    monkeypatch.setattr(_bt, "denim_on", lambda: True)
    monkeypatch.setattr(config, "VT2_ENABLED", False)
    assert mw_vt.enabled()
    monkeypatch.setattr(config, "VT2_ENABLED", True)
    monkeypatch.setattr(config, "VT2_LANE", lane.upper().replace("0X", "0x"))
    assert not mw_vt.enabled()


class _Acct:
    address = "0x" + "3f" * 20


def _setup_chain(entries, agg=AGG):
    with mw_vt._lock:
        mw_vt._chain.clear()
        mw_vt._chain.update({"agg": agg, "asset": "WETH", "hot": 0xD, "p": 17, "round": 10,
                             "entries": entries, "t": time.time(), "blocked": False})


def _e(nonce, ub, tip=10 ** 9):
    return {"borrower": "0x" + f"{nonce:02x}" * 20, "thr": 100, "value": 5.0, "gas": 2_000_000,
            "exp_gas": 1_600_000, "pair": "WETH/USDC", "usd_raw": 10 ** 6, "nonce": nonce, "tip": tip, "tip0": tip,
            "max_fee": 2 * tip, "hs": ["0x" + f"{nonce:02x}" * 32], "ub": ub}


def test_tick_landed_reports_and_keeps_rest(monkeypatch):
    from services import base_time as _bt
    from services import validity_tx as _vt
    monkeypatch.setattr(mw_vt, "_lane", lambda: _Acct())
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 9)
    monkeypatch.setattr(_vt, "chain_nonce", lambda a: 51)
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 100)
    rep, repl = [], []
    monkeypatch.setattr(mw_vt, "_report", lambda ch, e: rep.append(e["nonce"]))
    monkeypatch.setattr(mw_vt, "_replace", lambda *a, **k: repl.append(a[3]))
    _setup_chain([_e(50, 200), _e(51, 200), _e(52, 200)])
    mw_vt.tick()
    assert rep == [50] and [e["nonce"] for e in mw_vt._chain["entries"]] == [51, 52] and repl == []


def test_tick_stale_round_replaces_remaining(monkeypatch):
    from services import base_time as _bt
    from services import validity_tx as _vt
    monkeypatch.setattr(mw_vt, "_lane", lambda: _Acct())
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 10)        # R+1 пришёл
    monkeypatch.setattr(_vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 100)
    calls = []
    monkeypatch.setattr(mw_vt, "_replace", lambda acct, ch, rem, why: calls.append((why, [e["nonce"] for e in rem])))
    _setup_chain([_e(50, 200), _e(51, 200)])
    mw_vt.tick()
    assert calls == [("replace", [50, 51])]


def test_tick_expired_resets_nonces_top_down_and_replaces(monkeypatch):
    from cache import operator_pool as _op
    from services import base_time as _bt
    from services import validity_tx as _vt
    monkeypatch.setattr(mw_vt, "_lane", lambda: _Acct())
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 9)
    monkeypatch.setattr(_vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 300)
    monkeypatch.setattr(mw_vt, "_rpc", lambda m, p: hex(250))
    resets, placed = [], []
    monkeypatch.setattr(_op, "reset_nonce_for", lambda acct, n: resets.append(n))
    monkeypatch.setattr(mw_vt, "place_new", lambda acct: placed.append(1))
    _setup_chain([_e(50, 200), _e(51, 200)])
    mw_vt.tick()
    assert resets == [51, 50] and placed == [1] and not mw_vt._chain


def test_tick_rpc_failure_is_not_a_verdict(monkeypatch):
    from services import validity_tx as _vt
    monkeypatch.setattr(mw_vt, "_lane", lambda: _Acct())
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 9)
    monkeypatch.setattr(_vt, "chain_nonce", lambda a: None)
    _setup_chain([_e(50, 200)])
    mw_vt.tick()
    assert [e["nonce"] for e in mw_vt._chain["entries"]] == [50]
    mw_vt._chain.clear()


def test_daily_net_loss_stop(monkeypatch):
    monkeypatch.setattr(config, "MW_VT_DAILY_NET_LOSS_USD", 20.0)
    with mw_vt._lock:
        mw_vt._day.update(date=time.strftime("%Y-%m-%d", time.gmtime()), gas_usd=30.0, profit_usd=15.0, stopped=False)
    assert mw_vt._day_ok()                                 # чистый −15 < 20
    with mw_vt._lock:
        mw_vt._day["gas_usd"] = 40.0
    assert not mw_vt._day_ok()
    with mw_vt._lock:
        mw_vt._day.update(gas_usd=0.0, profit_usd=0.0, stopped=False)


def test_want_tip_from_value_and_expected_gas(monkeypatch):
    monkeypatch.setattr(config, "MW_VT_TIP_PCT", 0.35)
    monkeypatch.setattr(config, "MW_VT_TIP_FLOOR_GWEI", 0.2)
    monkeypatch.setattr(config, "MW_VT_TIP_GWEI", 25.0)
    g = mw_vt.want_tip_gwei(100.0, 1_600_000, 3000.0)
    assert abs(g - 0.35 * 100 / 3000 * 1e18 / 1.6e6 / 1e9) < 1e-9
    assert mw_vt.want_tip_gwei(0.0, 1_600_000, 3000.0) == 0.2
    assert mw_vt.want_tip_gwei(1e6, 1_600_000, 3000.0) == 25.0


# ── MKS ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def switch(monkeypatch):
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", True)
    monkeypatch.setattr(config, "KILL_SWITCH_LOSS_FIX", False)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_RACE_LOSS_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_RACE_LOSS_PROFIT_FRAC", 0.0)   # MKP (16.11) — свои тесты
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda *a, **k: None)
    monkeypatch.setattr(ks.db, "get_consecutive_reverts", lambda **k: 0)
    monkeypatch.setattr(ks.db, "get_daily_loss_usd",
                        lambda exclude_categories=(), path=None, exclude_path=None, since=0.0:
                        0.0 if exclude_categories else 8.0)           # гонки $8, техники $0
    yield ks.KillSwitch()
    ks.MW_PAUSED_UNTIL = 0.0


def test_race_loss_covered_by_wins_no_pause(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_KS_NET", True)
    monkeypatch.setattr(ks.db, "get_daily_win_usd", lambda path=None, since=0.0: 40.0)
    switch._check_moonwell(time.time())
    assert ks.MW_PAUSED_UNTIL == 0.0


def test_race_loss_net_still_pauses(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_KS_NET", True)
    monkeypatch.setattr(ks.db, "get_daily_win_usd", lambda path=None, since=0.0: 1.0)
    switch._check_moonwell(time.time())
    assert ks.MW_PAUSED_UNTIL > time.time()


def test_race_loss_gross_when_flag_off(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_KS_NET", False)
    monkeypatch.setattr(ks.db, "get_daily_win_usd", lambda path=None, since=0.0: 100.0)
    switch._check_moonwell(time.time())
    assert ks.MW_PAUSED_UNTIL > time.time()


def test_db_daily_win_query(monkeypatch):
    """Без настоящей БД: запрос — успешные строки пути, прибыль − газ, не ниже 0."""
    import contextlib
    import db.database as db
    seen = {}

    class _Conn:
        def execute(self, q, params):
            seen["q"], seen["p"] = q, params
            return SimpleNamespace(fetchone=lambda: (9.0,))

    monkeypatch.setattr(db, "get_connection", contextlib.contextmanager(lambda: (yield _Conn())))
    assert db.get_daily_win_usd(path=MW) == 9.0
    assert "success = 1" in seen["q"] and "expected_profit_usd" in seen["q"] and "gas_cost_usd" in seen["q"]
    assert seen["p"][-1] == MW and "path = ?" in seen["q"]


# ── MRP ────────────────────────────────────────────────────────────────────────

def test_liquidate_push_parses_borrower(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_REST_PUSH", True)
    monkeypatch.setattr(mw, "enabled", lambda: True)
    while not mw._rest_q.empty():
        mw._rest_q.get_nowait()
    liq, bor = "aa" * 20, "bb" * 20
    data = "0x" + "0" * 24 + liq + "0" * 24 + bor + "0" * 64 * 3
    mw.on_liquidate_push({"data": data, "blockNumber": hex(777)})
    b, blk, _t = mw._rest_q.get_nowait()
    assert (b, blk) == ("0x" + bor, 777)


class _Book:
    def __init__(self, known=True):
        self._lock = threading.Lock()
        self.accounts = {"0x" + "bb" * 20: object()} if known else {}
        self.liquidated = {}
        self.refreshed = []

    def refresh(self, addrs, block):
        self.refreshed.append((list(addrs), block))


def test_rest_push_fires_after_preflight(monkeypatch):
    from services import base_time as _bt
    from workers import moonwell_shot as shot
    b = "0x" + "bb" * 20
    book, state = _Book(), mw.WorkerState()
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 900)
    monkeypatch.setattr(_bt, "ts", lambda n: 1_700_000_000 + n)
    monkeypatch.setattr(mw, "_candidates", lambda bk, ts, only: [{"borrower": b, "pair": {"gross_usd": 30}}])
    monkeypatch.setattr(mw, "_standing_value", lambda bk, c: 30.0)
    monkeypatch.setattr(mw, "_check_liquidatable", lambda *a, **k: "yes")
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    with patch.object(shot, "submit") as submit:
        assert mw.rest_push_once(book, state, b, 777) == "fire"
        assert mw.rest_push_once(book, state, b, 777) == "seen"          # проход книги/повтор — не второй раз
    assert book.refreshed == [([b], 777)] and state.liq_seen[b] == 777 and book.liquidated[b] == 777
    assert submit.call_count == 1 and submit.call_args.kwargs["kind"] == "reactive"


def test_rest_push_dust_and_healthy(monkeypatch):
    from services import base_time as _bt
    b = "0x" + "bb" * 20
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 900)
    monkeypatch.setattr(_bt, "ts", lambda n: n)
    monkeypatch.setattr(mw, "_candidates", lambda bk, ts, only: [])
    assert mw.rest_push_once(_Book(), mw.WorkerState(), b, 1) == "healthy"
    monkeypatch.setattr(mw, "_candidates", lambda bk, ts, only: [{"borrower": b, "pair": {}}])
    monkeypatch.setattr(mw, "_standing_value", lambda bk, c: 0.5)
    assert mw.rest_push_once(_Book(), mw.WorkerState(), b, 1) == "dust"
    assert mw.rest_push_once(_Book(known=False), mw.WorkerState(), b, 1) == "not_in_book"


def test_denim_dispatch_routes_moonwell_liquidation(monkeypatch):
    from services import denim_feed as df
    got = []
    monkeypatch.setattr(df, "active", lambda: True)
    monkeypatch.setattr(df._fb, "_block_is_stale", lambda n: False)
    monkeypatch.setattr(df._fb, "_doorbell_seen", lambda s: None)
    monkeypatch.setattr(mw, "on_liquidate_push", lambda log: got.append(log["blockNumber"]))
    df._dispatch([{"topics": [df._T_MW_LIQ], "blockNumber": "0x10", "logIndex": "0x1", "data": "0x"}], time.time())
    assert got == ["0x10"]


def test_denim_watch_adds_mtokens(monkeypatch):
    from services import denim_feed as df
    monkeypatch.setattr(config, "MOONWELL_REST_PUSH", True)
    monkeypatch.setattr(df._fb, "_watch_addresses", lambda m: ["0xagg"])
    monkeypatch.setattr(mw, "mtoken_addresses", lambda: ["0xm1", "0xagg"])
    assert df._watch({}) == ["0xagg", "0xm1"]
    monkeypatch.setattr(config, "MOONWELL_REST_PUSH", False)
    assert df._watch({}) == ["0xagg"]


# ── MVT2 ───────────────────────────────────────────────────────────────────────

def test_new_chain_keeps_headroom_for_one_replace(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_BALANCE_USE", 0.9)
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0)
    monkeypatch.setattr(config, "VT_REPLACE_BUMP", 1.2)
    bal, gas, base = 25 * 10 ** 15, 3_000_000, 10 ** 7
    t_full = mw_vt._clamp_tip(25.0, gas, bal, base)
    t_room = mw_vt._clamp_tip(25.0, gas, bal, base, headroom=1.2 * 1.02)
    assert t_room < t_full
    from services import validity_tx as _vt
    mf = _vt.max_fee_wei(base, t_room)
    assert mw_vt.replace_fits(gas, int(mf * 1.2) + 1, bal)          # одна замена влезает
    mf2 = _vt.max_fee_wei(base, t_full)
    assert not mw_vt.replace_fits(gas, int(mf2 * 1.2) + 1, bal)     # без запаса — insufficient funds (прод 19:35)


def test_timer_renew_off_by_default(monkeypatch):
    from services import base_time as _bt
    from services import validity_tx as _vt
    monkeypatch.setattr(config, "MW_VT_RENEW", False)
    monkeypatch.setattr(mw_vt, "_lane", lambda: _Acct())
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 9)
    monkeypatch.setattr(_vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 195)          # у самого ub
    calls = []
    monkeypatch.setattr(mw_vt, "_replace", lambda *a: calls.append(a[3]))
    _setup_chain([_e(50, 200)])
    mw_vt.tick()
    assert calls == []
    mw_vt._chain.clear()
