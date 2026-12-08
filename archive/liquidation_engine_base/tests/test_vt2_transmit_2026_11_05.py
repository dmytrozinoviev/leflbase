"""VT2 (05.11): путь 2 — стоящая validity tx (пачка V6) с условием на answer(R+1) агрегатора OCR2."""
import time

import pytest

import config
from services import validity_tx as vt
from workers import vt2_transmit as v2

CBETH_AGG = "0x71e021bc2e8a709b72ac7b6036e5b2bf30f263d0"


def test_tx_slot_matches_chain_trace():
    # prestateTracer 0x8e6b789f (cbETH round 38084): слот 0x9d88d582…
    assert hex(v2.tx_slot(38084)) == "0x9d88d5820f9cad548a1441271d4f73687cc4c13cee681de7c76239b08d301405"


def test_threshold_ratio_closed_form():
    assert v2.threshold_ratio(1.02, 1) == pytest.approx(1 / 1.02)          # залог: падение на ~1.96%
    assert v2.threshold_ratio(1.02, -1) == pytest.approx(1.02)             # заём: рост на 2%
    assert 1.02 * v2.threshold_ratio(1.02, 1) ** 1 == pytest.approx(1.0)


def test_predicates_guard_empty_slot_and_direction():
    p = v2.predicates(CBETH_AGG, 38085, 250_000_000_000, -1, 999)
    slot = vt.h32(v2.tx_slot(38085))
    assert p[0]["params"]["slot"] == slot and p[0]["params"]["op"] == ">" and int(p[0]["params"]["value"], 16) == 0
    assert p[1]["params"]["op"] == "<" and int(p[1]["params"]["value"], 16) == 250_000_000_000
    assert int(p[0]["params"]["mask"], 16) == v2.U192
    assert p[2] == vt.pred_block("<=", 999)
    assert v2.predicates(CBETH_AGG, 1, 5, +1, 9)[1]["params"]["op"] == ">"


def _w(b, hf, prize_debt=1000.0, mid="0xM1", asset="cbETH"):
    rec = {"market_id": mid, "market_params": {"lltv_wad": 860000000000000000}, "oracle": "0xO",
           "debt_usd": prize_debt, "liq_bonus": 0.05, "collateral_symbol": asset, "debt_symbol": "USDC"}
    return {"asset": asset, "borrower": b, "record": rec, "state": {"hf": hf}, "price": 2500.0, "round": 1, "ts": time.time()}


def test_choose_best_market_and_earliest_threshold(monkeypatch):
    from workers import svr_shot
    monkeypatch.setattr(svr_shot, "feed_exponent", lambda o, s, fetch=True: 1)
    warm = [_w("0xa", 1.010), _w("0xb", 1.005), _w("0xc", 1.002, 10.0, mid="0xM2"), _w("0xd", 1.20)]
    g = v2.choose(warm, 0.03, 1.0)
    assert g["market"] == "0xM1" and g["direction"] == -1
    assert [b for b, _ in g["recs"]] == ["0xa", "0xb"]                    # 0xd вне досягаемости 3%
    assert g["ratio"] == pytest.approx(1 / 1.005)                          # ближайшая к HF=1 будит пачку
    assert v2.choose(warm, 0.03, 1e9) is None


@pytest.fixture
def env(monkeypatch):
    import core.kill_switch as ks
    from cache import operator_pool as op
    from services import base_time as bt
    st = {"next": 139, "reset": [], "sent": [], "round": 38090, "receipt": None, "head": 100, "chain_nonce": 139}
    monkeypatch.setattr(op, "allocate_nonce_for", lambda a: st.__setitem__("next", st["next"] + 1) or st["next"] - 1)
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: st["reset"].append(n))
    monkeypatch.setattr(bt, "first_block_at", lambda t: st["head"])
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", 0.0)
    ks.KILL_EVENT.clear()
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    class _L:
        address = "0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B"
    monkeypatch.setattr(v2, "_lane", lambda: _L())
    monkeypatch.setattr(vt, "chain_nonce", lambda a: st["chain_nonce"])
    g = {"asset": "cbETH", "market": "0xM1", "direction": -1, "ratio": 0.99, "recs": [("0xa", {})], "prize": 50.0,
         "w": {"price": 2500.0}}
    monkeypatch.setattr(v2, "choose", lambda warm, reach, mp: g)
    monkeypatch.setattr(v2, "_warm_now", lambda: [])
    monkeypatch.setattr(v2, "_mw_opp", lambda: None)
    monkeypatch.setattr(v2, "_agg_of", lambda a: CBETH_AGG)
    monkeypatch.setattr(v2, "layout_ok", lambda a: True)
    monkeypatch.setattr(v2, "read_round", lambda a: st["round"])
    monkeypatch.setattr(v2, "_build", lambda g, ub: {"calldata": b"x", "gas": 1_000_000, "thr": 2475_00000000, "n": 1,
                                                     "pair": "cbETH/USDC"})
    monkeypatch.setattr(v2, "_tip_for", lambda acct, gas, want: int(want * 1e9))

    def send(acct, nonce, plan, preds, tip, fee_floor=0):
        st["sent"].append((nonce, preds, tip))
        st.setdefault("floors", []).append(fee_floor)
        return True, f"0xh{len(st['sent'])}", max(fee_floor, tip + 1)
    monkeypatch.setattr(v2, "_send", send)
    monkeypatch.setattr(v2, "_receipt", lambda hs: st["receipt"])

    def rpc(method, params):
        if method == "eth_blockNumber":
            return hex(st["head"])
        raise AssertionError(method)
    monkeypatch.setattr(v2, "_rpc", rpc)
    v2._pending.clear()
    v2._stale.clear()
    v2._scan_at[0] = 0.0
    monkeypatch.setattr(config, "VT2_SCAN_SEC", 0.0, raising=False)
    yield st
    v2._pending.clear()
    v2._stale.clear()


def test_tick_places_then_replaces_on_round_change(env):
    v2.tick()
    assert len(env["sent"]) == 1
    nonce, preds, tip = env["sent"][0]
    assert nonce == 139 and preds[0]["params"]["slot"] == vt.h32(v2.tx_slot(38091))
    assert v2._pending["round"] == 38091 and v2._pending["ub"] == 100 + config.VT2_LIFETIME_BLOCKS
    # transmit 38091 пришёл, наша не легла → замена ТЕМ ЖЕ nonce на 38092, tip выше
    env["round"] = 38091
    v2.on_transmit("cbETH", 38091)
    assert v2._stale.is_set()
    v2.tick()
    nonce2, preds2, tip2 = env["sent"][1]
    assert nonce2 == 139 and tip2 > tip
    assert preds2[0]["params"]["slot"] == vt.h32(v2.tx_slot(38092))
    assert v2._pending["hs"] == ["0xh1", "0xh2"]
    assert env["reset"] == []


def test_tick_landed_consumes_nonce(env):
    v2.tick()
    env["receipt"] = {"blockNumber": hex(200), "transactionIndex": "0x3", "status": "0x1", "transactionHash": "0xh1"}
    env["round"] = 38091
    env["chain_nonce"] = 140                           # счётчик цепи ушёл за наш nonce — легла
    v2.on_transmit("cbETH", 38091)
    v2.tick()
    assert v2._pending == {} and env["reset"] == [] and v2._stats["landed"] >= 1


def test_tick_landed_without_receipt_by_chain_nonce(env):
    v2.tick()
    env["round"] = 38091
    env["chain_nonce"] = 140                           # квитанция не прочиталась — всё равно легла
    v2.tick()
    assert v2._pending == {} and env["reset"] == []


def test_tick_nonce_read_failure_is_not_a_verdict(env):
    v2.tick()
    env["head"] = 100 + config.VT2_LIFETIME_BLOCKS + 5
    env["chain_nonce"] = None                          # RPC упал — ни отката, ни новой постановки
    v2.tick()
    assert env["reset"] == [] and len(env["sent"]) == 1 and v2._pending


def test_tick_renews_before_expiry_same_nonce(env):
    v2.tick()
    ub = v2._pending["ub"]
    env["head"] = ub - 3                               # в окне продления (lead 15), раунд не менялся
    v2.tick()
    nonce2, _preds2, tip2 = env["sent"][1]
    assert nonce2 == 139 and tip2 > env["sent"][0][2]
    assert v2._pending["ub"] == ub - 3 + config.VT2_LIFETIME_BLOCKS
    assert env["floors"][1] > 0                        # maxFee замены тоже выше
    assert env["reset"] == []


def test_tick_renew_cap_lets_expire(env, monkeypatch):
    monkeypatch.setattr(config, "VT_RENEW_MAX_MULT", 1.1, raising=False)
    v2.tick()
    env["head"] = v2._pending["ub"] - 3
    v2.tick()
    assert len(env["sent"]) == 1 and v2._pending.get("renew_blocked")


def test_round_change_detected_without_hook(env):
    # Moonwell: хук ленты Morpho не пришёл — раунд читается с цепи на каждом шаге
    v2.tick()
    env["round"] = 38091
    v2.tick()
    assert len(env["sent"]) == 2 and env["sent"][1][1][0]["params"]["slot"] == vt.h32(v2.tx_slot(38092))


def test_on_round_agg_wakes(env):
    v2.tick()
    v2.on_round_agg(CBETH_AGG.upper())
    assert v2._stale.is_set()


def test_tick_expired_resets_nonce_and_replaces(env):
    v2.tick()
    env["head"] = 100 + config.VT2_LIFETIME_BLOCKS + 5
    v2.tick()
    assert env["reset"] == [139]                       # счётчик цепи = 139: не легла
    assert len(env["sent"]) == 2                       # новый цикл сразу


def test_other_asset_transmit_ignored(env):
    v2.tick()
    v2.on_transmit("AERO", 999999)
    assert not v2._stale.is_set()


def test_pool_excludes_vt2_lane(monkeypatch):
    from core.adapters.base import ProtocolAdapter

    class A:
        def __init__(self, a):
            self.address = a
    ops = [A("0x1C1370931B3e893e13e03f3A50907db7c5024a64"), A("0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B")]
    class _Ad:
        pool_operators = ProtocolAdapter.pool_operators
    ad = _Ad()
    ad._operators = ops
    ad._primary_account = None
    monkeypatch.setattr(config, "VT2_ENABLED", True)
    monkeypatch.setattr(config, "VT2_LANE", "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b")
    assert [a.address for a in ad.pool_operators] == ["0x1C1370931B3e893e13e03f3A50907db7c5024a64"]
    monkeypatch.setattr(config, "VT2_ENABLED", False)
    assert len(ad.pool_operators) == 2


def test_bisect_ratio_finds_hf_one():
    # HF = 1.02 × x (залог) → x* = 1/1.02
    x = v2._bisect_ratio(lambda v: 1.02 * v, 0.97, 1.0)
    assert x == pytest.approx(1 / 1.02, rel=1e-6)
    assert 1.02 * x >= 1.0                              # верхняя граница: при x* позиция ещё здорова/на грани


def test_opportunities_pick_highest_value(monkeypatch):
    monkeypatch.setattr(v2, "_morpho_opp", lambda: {"src": "v6", "value": 40.0})
    monkeypatch.setattr(v2, "_mw_opp", lambda: {"src": "mw", "value": 120.0})
    assert [o["src"] for o in v2._opportunities()] == ["mw", "v6"]
    monkeypatch.setattr(v2, "_mw_opp", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert [o["src"] for o in v2._opportunities()] == ["v6"]     # сбой источника не роняет другой


def test_place_moonwell_opp_targets_v3_contract(env, monkeypatch):
    mw = {"src": "mw", "asset": "AERO", "agg": CBETH_AGG, "direction": -1, "thr": 59_000_000, "value": 120.0,
          "to": "0x2Dc6bfEe0089Bc39FB831E3E9184F2aFe3614C43", "calldata": b"mw", "gas": 2_000_000, "n": 1,
          "pair": "AERO/USDC", "desc": "MW paid AERO/USDC"}
    monkeypatch.setattr(v2, "_mw_opp", lambda: mw)
    monkeypatch.setattr(v2, "choose", lambda warm, reach, mp: None)
    seen = []
    monkeypatch.setattr(v2, "_send", lambda acct, nonce, plan, preds, tip, floor=0: (seen.append(plan) or True, "0xmw", tip + 1))
    assert v2.place() is True
    assert seen[0]["to"] == mw["to"] and seen[0]["calldata"] == b"mw"
    assert v2._pending["src"] == "mw" and v2._pending["thr"] == 59_000_000


def test_mw_opp_threshold_and_paid_calldata(monkeypatch):
    """Книга из одной позиции: залог AERO на OCR2-обёртке, HF ∝ цене; порог x* = 1/1.01."""
    import types
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    import analysis.moonwell_hf as mh
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(config, "MOONWELL_PAID_UNLOCK", True, raising=False)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x2Dc6bfEe0089Bc39FB831E3E9184F2aFe3614C43", raising=False)
    monkeypatch.setattr(config, "MOONWELL_PAID_MIN_USD", 5.0, raising=False)
    mk = types.SimpleNamespace(price=60_000_000 * 10 ** 10 * 10 ** 0, accrued=lambda ts: "acc")
    markets = {"0xmAERO": mk}
    acc = types.SimpleNamespace(borrow={"0xmUSDC": 1}, assets_in=("0xmAERO",), m_balance={"0xmAERO": 10})
    book = object()
    fi = types.SimpleNamespace(m="0xmAERO", klass="ocr2_wrapper", feed="0xWRAP", symbol="AERO", token_decimals=18,
                               feed_decimals=8)

    class Feeds:
        def ocr2_aggregators(self):
            return ["0xagg"]

        def markets_of(self, agg):
            return [fi]

        def pending_prices(self, agg, answer):
            return {"0xmAERO": answer}
    monkeypatch.setattr(mw, "get_book", lambda: book)
    monkeypatch.setattr(mw, "get_feeds", lambda: Feeds())
    monkeypatch.setattr(mw, "_snapshot", lambda b: ({"0xB": acc}, markets, 1, 1))
    a0 = 60_000_000

    def fake_hf(a, m, prices=None):
        p = (prices or {}).get("0xmAERO", a0)
        return 1.01 * p / a0
    monkeypatch.setattr(mh, "hf", fake_hf)
    monkeypatch.setattr(shot, "rank_pairs", lambda *a, **k: [{"m_coll": "0xmAERO", "m_loan": "0xmUSDC",
                                                              "coll_sym": "AERO", "loan_sym": "USDC", "p_loan": 10 ** 30,
                                                              "quote": {}, "redeem_usd": 1, "repay_usd": 1}])
    monkeypatch.setattr(shot, "paid_pair", lambda p: p)
    monkeypatch.setattr(shot, "best_plan", lambda pairs, markets: ({"est_usd": 50.0, "repay": 7, "legs": [], "gas": 1_000_000},
                                                                   pairs[0], None))
    got = {}
    monkeypatch.setattr(shot, "encode_liquidate_paid", lambda *a: got.setdefault("args", a) and b"cd")
    from services import hot_prep
    monkeypatch.setattr(hot_prep, "wait_if_hot", lambda bg=True: None)
    o = v2._mw_opp()
    assert o is not None and o["src"] == "mw" and o["direction"] == -1
    x = 1 / 1.01
    assert o["thr"] == pytest.approx(a0 * x * 0.999, rel=1e-4)           # VT2M: условие — уже ЗА порогом
    assert got["args"][2] == "0xB" and got["args"][6] == "0xWRAP"        # заёмщик и обёртка залога
    assert o["to"].lower().startswith("0x2dc6") and o["gas"] == 1_300_000


def test_scan_throttled_without_target(monkeypatch):
    calls = []
    monkeypatch.setattr(v2, "place", lambda replace=None: calls.append(1) or False)
    monkeypatch.setattr(config, "VT2_SCAN_SEC", 10.0, raising=False)
    v2._pending.clear()
    v2._scan_at[0] = 0.0
    v2.tick()
    v2.tick()                                          # второй шаг через миг — скан не повторяется (CPU)
    assert calls == [1]


def test_status_line_prints_without_target():
    v2._pending.clear()
    line = v2.status_line()
    assert line.startswith("[VT2] status placed=") and "pending=—" in line


def test_build_margin_beyond_threshold(monkeypatch):
    # VT2M (прод 05.11 23:10:55): порог условия при падении — НИЖЕ цены HF=1, при росте — выше
    from workers import v6_batch as v6
    monkeypatch.setattr(config, "VT2_PRICE_MARGIN_BPS", 10, raising=False)
    monkeypatch.setattr(config, "chainlink_scale", lambda a: 1e8, raising=False)
    monkeypatch.setattr(v6, "predicted_price", lambda rec, syms, r: 1)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 1)
    monkeypatch.setattr(v6, "_legs_for", lambda rec, s, p: ([1], 0))
    monkeypatch.setattr(v6, "encode_batch", lambda *a: b"x")
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda u, r: 0)
    rec = {"market_params": {"loanToken": "0x1", "collateralToken": "0x2", "oracle": "0x3", "irm": "0x4",
                             "lltv_wad": 1}}
    down = {"asset": "cbETH", "direction": -1, "ratio": 1 / 1.0049, "recs": [("0xa", rec)], "w": {"price": 2530.9498}}
    thr = v2._build(down, 0)["thr"] / 1e8
    assert thr < 2530.9498 / 1.0049 and thr == pytest.approx(2530.9498 / 1.0049 * 0.999, rel=1e-6)
    assert not (2520.5579 < thr)                       # раунд 38147 условие больше не будит
    up = dict(down, direction=1, ratio=1.0049)
    assert v2._build(up, 0)["thr"] / 1e8 > 2530.9498 * 1.0049


def test_vt2_tip_from_value_and_renew_cap_relative_to_initial(env, monkeypatch):
    # VTV: ставка VT2 — от ценности цели; потолок продления — от исходной ставки этой цели, не от настройки
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(config, "VT2_TIP_PCT", 0.02, raising=False)
    monkeypatch.setattr(config, "VT2_TIP_FLOOR_GWEI", 1.0, raising=False)
    monkeypatch.setattr(config, "VT2_TIP_GWEI", 20.0, raising=False)
    monkeypatch.setattr(config, "VT_RENEW_MAX_MULT", 1.1, raising=False)
    g = {"asset": "cbETH", "market": "0xM1", "direction": -1, "ratio": 0.99, "recs": [("0xa", {})], "prize": 715.0,
         "w": {"price": 2500.0}}
    monkeypatch.setattr(v2, "choose", lambda warm, reach, mp: g)
    v2.tick()
    tip0 = env["sent"][0][2]
    assert tip0 == pytest.approx(0.02 * 715 / 2200 * 1e18 / 1_000_000, rel=1e-3)   # 6.5 gwei на 1M газа
    assert v2._pending["tip0"] == tip0
    env["head"] = v2._pending["ub"] - 3
    v2.tick()                                             # продление ×1.2 > ×1.1 исходной — не растим
    assert len(env["sent"]) == 1 and v2._pending.get("renew_blocked")


def test_place_nonce_too_low_resyncs_lane(env, monkeypatch):
    """VNR (20.11): перевод с полосы VT2G израсходовал её nonce → «nonce too low: next nonce N» → счётчик → N
    (было: reset тем же nonce, VT2G стоял до NONCE_SYNC)."""
    from workers import v6_batch as v6
    calls = []
    monkeypatch.setattr(v6, "_vt_nonce_resync", lambda acct, nonce, res, where: calls.append((nonce, where)) or True)
    monkeypatch.setattr(v2, "_send", lambda acct, nonce, plan, preds, tip, floor=0:
                        (False, "{'code': -32000, 'message': 'nonce too low: next nonce 141, tx nonce 139'}", 0))
    assert v2.place() is False
    assert calls == [(139, "vt2")] and env["reset"] == []


def test_next_wait_wakes_at_expiry(monkeypatch):
    """VGW (20.11): шаг цикла — до истечения стоящей tx (ub + 3 блока), не полный VT2_TICK_SEC."""
    import time as _t
    from services import base_time as bt
    monkeypatch.setattr(config, "VT2_TICK_SEC", 2.0, raising=False)
    v2._pending.clear()
    assert v2._next_wait() == 2.0
    now = _t.time()
    v2._pending.update({"ub": 1000})
    monkeypatch.setattr(bt, "t", lambda n: now + 0.5 if n == 1003 else 0.0)
    assert 0.3 < v2._next_wait() <= 0.5
    monkeypatch.setattr(bt, "t", lambda n: now - 5)
    assert v2._next_wait() == 0.05
    v2._pending.clear()
