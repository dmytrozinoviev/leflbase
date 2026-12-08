"""
BR9d (BR0 §5.9a пп. 3–4) — совместная продажа выстрелов одного N*.

Реплей BR9a: в раундах каскада 15.09 — 12, 20 и 36 целей cbXRP/USDC в одном N*, а выстрел по времени
готовил 3 и планировал каждый на одном и том же состоянии пулов. Реальный раунд 51354208 (12 целей,
исполнение подряд одним eth_call): независимые планы top 12 — 5 ok / 7 ProfitTooLow, совместные (тики) —
10 ok / 0 ревертов, +$17.6k против $15.6k у нынешнего top 3.

1. Роутер: consume_legs / overlaid — пулы после ног выстрела; колпаки shot / round.
   Реальный блок 51357174 (фикстура BR9c): второй план на наложении окупается, независимый — нет.
2. Адаптер: plan_liquidation(…, pool_overlay) — план на наложении.
3. svr_shot: SVR_SHOT_JOINT — confirm параллельно, план на наложении, полоса по свободному остатку,
   чаевые не растут по порядку плана, lane_funds; [SVR_SHOT] joint в обоих состояниях флага.
"""
import json
import os

import pytest
from eth_account import Account

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache import operator_pool as op_pool
from cache.execution_state import clear_execution
from cache.price_cache import update_price
from core.adapters import morpho_v5_router as router
from core.adapters.v5_pools import V5_POOLS
from services import v5_pool_state as ps
from workers import morpho_gate, sniper_broadcast, svr_shot

FX = os.path.join(os.path.dirname(__file__), "fixtures", "br9c_block_51357174_cbxrp.json")
META = {m["pool"].lower(): m for m in V5_POOLS}


def _fx():
    fx = json.load(open(FX))
    tk = {p: {"tk": v["tk"], "net": {int(k): x for k, x in v["net"].items()},
              "lo": v["lo"], "hi": v["hi"], "center": v["center"]} for p, v in fx["ticks"].items()}
    gs = lambda p, now: dict(fx["states"][p.lower()], ts=0.0) if p.lower() in fx["states"] else None  # noqa: E731
    gt = lambda p, now: tk.get(p.lower())  # noqa: E731
    return fx, gs, gt


# ── 1. роутер ────────────────────────────────────────────────────────────────

def test_overlaid_prefers_overlay_and_empty_is_identity():
    gs = lambda p, now: {"src": "base", "p": p}  # noqa: E731
    assert router.overlaid(gs, None) is gs
    assert router.overlaid(gs, {}) is gs
    g = router.overlaid(gs, {"0xaa": {"src": "overlay"}})
    assert g("0xAA", 0.0)["src"] == "overlay"
    assert g("0xbb", 0.0)["src"] == "base"


def test_consume_legs_moves_price_and_second_plan_gets_less():
    fx, gs, gt = _fx()
    seized = sum(l["amount"] for l in fx["legs"])
    rpc = fx["repaid"] / seized
    coll = 2 * seized
    a = router.plan_split("cbXRP", "USDC", coll, rpc, 0.0, gs, 0.0, gt)
    assert a["seized"] > 0
    ov = router.consume_legs(a["legs"], gs, 0.0, gt, caps="shot")
    touched = {h[0].lower() for l in a["legs"] for h in l["hops"]}
    assert set(ov) == touched
    for k in touched:                                   # залог продан → цена залога в пуле ниже
        p0 = router._Pool(META[k], gs(k, 0.0))
        p1 = router._Pool(META[k], ov[k])
        assert p1.sp != p0.sp
        assert ov[k]["sqrtP0"] is None and ov[k]["out0"] == 0.0     # shot: колпаки — от нового состояния
    b_joint = router.plan_split("cbXRP", "USDC", coll, rpc, 0.0, router.overlaid(gs, ov), 0.0, gt)
    b_indep = router.plan_split("cbXRP", "USDC", coll, rpc, 0.0, gs, 0.0, gt)
    assert b_joint["seized"] < b_indep["seized"]        # после первого выстрела пулы беднее
    # исполнение второго выстрела ПОСЛЕ первого (тики, как pool.swap): совместный окупается, независимый — нет
    after = router.overlaid(gs, ov)
    real_joint = router.reprice_legs(b_joint["legs"], after, 0.0, gt, partial=True)
    real_indep = router.reprice_legs(b_indep["legs"], after, 0.0, gt, partial=True)
    assert real_joint >= b_joint["seized"] * rpc
    assert real_indep < b_indep["seized"] * rpc         # = ProfitTooLow в цепи


def test_consume_legs_round_caps_are_cumulative():
    fx, gs, gt = _fx()
    seized = sum(l["amount"] for l in fx["legs"])
    rpc = fx["repaid"] / seized
    a = router.plan_split("cbXRP", "USDC", 2 * seized, rpc, 0.0, gs, 0.0, gt)
    ov_r = router.consume_legs(a["legs"], gs, 0.0, gt, caps="round")
    ov_s = router.consume_legs(a["legs"], gs, 0.0, gt, caps="shot")
    k = next(iter(ov_r))
    assert ov_r[k]["sqrtP0"] == pytest.approx(float(gs(k, 0.0)["sqrtP"]))   # цена ДО раунда
    assert ov_r[k]["out0"] + ov_r[k]["out1"] > 0
    b_round = router.plan_split("cbXRP", "USDC", 2 * seized, rpc, 0.0, router.overlaid(gs, ov_r), 0.0, gt)
    b_shot = router.plan_split("cbXRP", "USDC", 2 * seized, rpc, 0.0, router.overlaid(gs, ov_s), 0.0, gt)
    assert b_round["seized"] <= b_shot["seized"]        # накопительный колпак режет второй выстрел сильнее


def test_consume_legs_shot_caps_track_reserves():
    fx, gs, gt = _fx()
    seized = sum(l["amount"] for l in fx["legs"])
    a = router.plan_split("cbXRP", "USDC", 2 * seized, fx["repaid"] / seized, 0.0, gs, 0.0, gt)
    ov = router.consume_legs(a["legs"], gs, 0.0, gt, caps="shot")
    leg = a["legs"][0]
    pool, tin = leg["hops"][0][0].lower(), leg["hops"][0][1]
    m, st = META[pool], gs(pool, 0.0)
    side_in = "bal0" if tin == m["t0"] else "bal1"
    side_out = "bal1" if side_in == "bal0" else "bal0"
    assert ov[pool][side_in] > float(st[side_in])       # залог пришёл в резерв
    assert ov[pool][side_out] < float(st[side_out])     # выход ушёл


def test_consume_legs_twice_accumulates_and_missing_pool_is_skipped():
    fx, gs, gt = _fx()
    seized = sum(l["amount"] for l in fx["legs"])
    a = router.plan_split("cbXRP", "USDC", 2 * seized, fx["repaid"] / seized, 0.0, gs, 0.0, gt)
    ov = router.consume_legs(a["legs"], gs, 0.0, gt, caps="shot")
    k = next(iter(ov))
    sp1 = ov[k]["sqrtP"]
    router.consume_legs(a["legs"], gs, 0.0, gt, ov, caps="shot")
    assert ov[k]["sqrtP"] != sp1                         # второй выстрел двигает дальше
    ghost = [{"amount": 10 ** 18, "hops": [("0x" + "11" * 20, "cbXRP", "USDC", "x")]}]
    n = len(ov)
    router.consume_legs(ghost, gs, 0.0, gt, ov)
    assert len(ov) == n


# ── 2. адаптер ───────────────────────────────────────────────────────────────

def test_adapter_plans_on_the_overlay(monkeypatch):
    fx, gs, gt = _fx()
    for p, st in fx["states"].items():
        ps.set_state(p, dict(st, ts=9e18))
    for p, t in json.load(open(FX))["ticks"].items():
        ps.set_ticks(p, {"tk": t["tk"], "net": {int(k): x for k, x in t["net"].items()},
                         "lo": t["lo"], "hi": t["hi"], "center": t["center"], "ts": 9e18})
    monkeypatch.setattr(config, "MORPHO_V5_TICK_MODEL", "on", raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", "0x" + "c5" * 20, raising=False)
    update_price("cbXRP", 3.0)
    update_price("WETH", 4500.0)
    from core.adapters.morpho_adapter import MorphoAdapter
    ad = MorphoAdapter(contract_address="0x" + "c5" * 20)
    seized = sum(l["amount"] for l in fx["legs"])
    rec = {"market_params": {"loanToken": config.USDC_ADDRESS,
                             "collateralToken": "0x" + "cb" * 20,
                             "oracle": "0x" + "aa" * 20, "irm": "0x" + "bb" * 20, "lltv_wad": 625 * 10 ** 15},
           "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "loan_decimals": 6,
           "oracle_price": fx["oracle_price"] if "oracle_price" in fx else int(fx["repaid"] / seized * 1.127 * 1e36),
           "collateral_raw": 2 * seized, "borrow_raw": 10 ** 15}
    try:
        a = ad.plan_liquidation(rec)
        ov = router.consume_legs(a["legs"], ps.get_state, 0.0 + 1, ps.get_ticks)
        b = ad.plan_liquidation(rec, None, pool_overlay=ov)
        assert b["seized"] < a["seized"]
        assert ad.plan_liquidation(rec, None, pool_overlay={})["seized"] == a["seized"]
    finally:
        ps.clear()


# ── 3. svr_shot ──────────────────────────────────────────────────────────────

V5 = "0x00000000000000000000000000000000000000c5"
_ORC = "0x00000000000000000000000000000000000000aa"


class _Adapter:
    contract_address = V5

    def __init__(self, ops, est=500.0):
        self.pool_operators = ops
        self.est = est
        self.calls = []

    def plan_liquidation(self, record, fresh=None, pool_overlay=None):
        self.calls.append((record["_b"], None if pool_overlay is None else id(pool_overlay),
                           dict(pool_overlay or {})))
        return {"v5": True, "gas_estimate": 500_000, "legs": [{"amount": 1, "hops": [(record["_b"], "x", "y", "v")]}]}

    def estimate_net_profit_usd(self, record, plan=None):
        return self.est - 10 * len(self.calls) % 7

    def build_liquidation(self, record, borrower, fresh=None, plan=None):
        return b"\x12" + borrower.encode()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_VERIFY", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE_MAX", 3, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_JOINT_MAX", 12, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", V5, raising=False)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    svr_shot._oracle_feeds.clear()
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds",
                        lambda o: {_ORC: ((config.CHAINLINK_FEEDS["cbXRP"].lower(), 1),)}.get(o, ()))
    monkeypatch.setattr(sniper_broadcast, "_hot_loop", object())
    monkeypatch.setattr(ps, "refresh_once", lambda w3=None: 0)
    # наложение в тесте — без пулов: consume_legs фиксирует, ЧТО ему передали
    consumed = []

    def _consume(legs, get_state, now, get_ticks=None, overlay=None, caps=None):
        overlay = {} if overlay is None else overlay
        consumed.append(legs)
        for l in legs:
            overlay[l["hops"][0][0]] = {"after": len(consumed)}
        return overlay
    monkeypatch.setattr(router, "consume_legs", _consume)
    svr_shot._shots.clear()
    svr_shot._live_skips.clear()
    for k in list(svr_shot._stats):
        svr_shot._stats[k] = 0
    monkeypatch.setattr(svr_shot.asyncio, "run_coroutine_threadsafe", lambda coro, loop: coro.close())
    now = float(int(svr_shot.time.time()))
    monkeypatch.setattr(svr_shot.time, "time", lambda: now)
    state = {"oracle_price": 152 * 10 ** 34, "collateral_raw": 10 ** 24, "borrow_raw": 5 * 10 ** 11,
             "borrow_shares": 1, "hf": 1.03}
    confirmed = []

    def _confirm(b, r):
        confirmed.append(b)
        return (False, state["oracle_price"], dict(state), "t")
    monkeypatch.setattr(morpho_gate, "_confirm_sync", _confirm)
    monkeypatch.setattr(svr_shot, "applied_answer", lambda asset: (683, 152_000_000))
    added = []
    yield {"now": now, "added": added, "consumed": consumed, "confirmed": confirmed, "mp": monkeypatch}
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)
        clear_execution(b)


def _put(env, n):
    out = []
    for i in range(n):
        b = "0x" + f"{i + 1:040x}"
        rec = {"_b": b, "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "lltv": 0.625,
               "collateral_tokens": 1_000.0, "base_debt_tokens": 500.0, "hf_anchor": 1.03,
               "anchor_p_coll": 1.52, "anchor_p_loan": 1.0, "debt_usd": 10_000.0 - 100 * i,
               "liq_bonus": 0.1268, "market_id": "0xm1", "oracle": _ORC}
        rec_cache.put(b, rec)
        aidx.set_borrower(b, ["cbXRP", "USDC"], "cbXRP")
        env["added"].append(b)
        out.append(b)
    return out


def _ops(*balances):
    out = []
    for bal in balances:
        a = Account.create()
        op_pool.register(a, 5)
        op_pool.set_balance_wei(a.address, bal)
        out.append(a)
    return out


def _go(env, adapter):
    from core.adapters import registry
    env["mp"].setattr(registry, "get_adapter", lambda name: adapter)
    env["mp"].setattr(svr_shot, "_submit_prep", lambda key: None)     # подготовку зовём сами
    update_price("cbXRP", 1.52)
    ev_block = int((env["now"] + 12.0 - config.BASE_GENESIS_TS) // 2) - 6
    shot = svr_shot.on_round("cbXRP", 684, 1.444, ev_block, 10.0, "preconf", now=env["now"])
    return svr_shot.arm_live(("cbXRP", 684)), shot


def test_flag_off_is_as_before_top3_and_prints_joint_shadow(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", False, raising=False)
    _put(env, 6)
    ad = _Adapter(_ops(10 ** 17, 10 ** 17, 10 ** 17, 10 ** 17))
    out, _shot = _go(env, ad)
    assert len(out) == 3
    signed_calls = ad.calls[:3]
    assert all(c[1] is None for c in signed_calls)      # подписанные — без наложения (как было)
    shadow = ad.calls[3:]                                # тень: те же 3 цели на наложении
    assert len(shadow) == 3 and all(c[1] is not None for c in shadow)
    assert shadow[0][2] == {} and len(shadow[2][2]) == 2
    o = capsys.readouterr().out
    assert "[SVR_SHOT] joint mode=off" in o and "cands=6 top=3 cut=3 signed=3" in o


def test_joint_on_plans_on_overlay_sorted_by_prize_and_tips_do_not_rise(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    bs = _put(env, 6)
    ad = _Adapter(_ops(10 ** 17, 10 ** 17, 10 ** 17, 10 ** 17), est=5_000.0)
    out, _shot = _go(env, ad)
    assert [e["borrower"] for e in out] == bs            # все 6 (потолок 12), по убыванию приза
    assert sorted(env["confirmed"]) == sorted(bs)        # confirm у каждой цели
    planned = [c for c in ad.calls if c[1] is not None][:6]
    assert planned[0][2] == {}                           # первый — на чистых пулах
    assert len(planned[5][2]) == 5                       # шестой — после пяти выстрелов
    assert len(env["consumed"]) == 6
    tips = [e["tip_wei"] for e in out]
    assert all(a >= b for a, b in zip(tips, tips[1:]))   # порядок в блоке = порядок продажи
    assert "[SVR_SHOT] joint mode=on" in capsys.readouterr().out


def test_joint_lane_by_free_balance_spreads_shots(env, monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    _put(env, 4)
    ops = _ops(10 ** 17, 10 ** 17)
    out, _ = _go(env, _Adapter(ops, est=5_000.0))
    lanes = [e["operator"].address for e in out]
    assert lanes.count(ops[0].address) == 2 and lanes.count(ops[1].address) == 2
    by = {}
    for e in out:
        by.setdefault(e["operator"].address, []).append(e["nonce"])
    assert all(v == sorted(v) and len(set(v)) == len(v) for v in by.values())    # n, n+1 на полосе


def test_joint_lane_funds_skip_when_lane_exhausted(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    _put(env, 3)
    # баланс на одну подпись по минимуму сети: второй выстрел на той же полосе не подписать
    one = int(650_000 * (int(0.005e9) * 3 + int(0.002e9)) * 1.2)
    ops = _ops(one)
    out, _ = _go(env, _Adapter(ops, est=5_000.0))
    assert len(out) == 1
    assert svr_shot.get_stats()["live_skips"].get("lane_funds", 0) >= 1


def test_joint_cap_and_cut(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_JOINT_MAX", 4, raising=False)
    _put(env, 7)
    out, _ = _go(env, _Adapter(_ops(10 ** 17, 10 ** 17, 10 ** 17, 10 ** 17), est=5_000.0))
    assert len(out) == 4
    assert len(env["confirmed"]) == 4                    # confirm только целей под потолком
    assert "cands=7 top=4 cut=3 signed=4" in capsys.readouterr().out


def test_joint_confirm_failure_skips_only_that_target(env, monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT", True, raising=False)
    bs = _put(env, 3)
    base = morpho_gate._confirm_sync

    def flaky(b, r):
        if b == bs[1]:
            raise RuntimeError("429")
        return base(b, r)
    monkeypatch.setattr(morpho_gate, "_confirm_sync", flaky)
    out, _ = _go(env, _Adapter(_ops(10 ** 17, 10 ** 17), est=5_000.0))
    assert [e["borrower"] for e in out] == [bs[0], bs[2]]
    assert svr_shot.get_stats()["live_skips"].get("prep_error", 0) == 1
