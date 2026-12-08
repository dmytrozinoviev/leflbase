"""SS (ревью пролива 10.11, cbXRP 2459): безубыточные одиночки за VTS2 — условия провала Atlas, долга цели и цены
каждого пула маршрута; свой счёт и стоп; текущий путь VT6 не меняется."""
import math

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)

Q96 = 2 ** 96
P_UNI = "0x6c561B446416E1A00E8E93E221854d6eA4171372"        # uniswap WETH/USDC
P_SLIP = "0xf0844016F0E92099D3D56ee13c6A50Df59E08781"       # slipstreamN WETH/cbXRP (t0 WETH, t1 cbXRP)
P_PANC = "0x170b6bFc071426aaB7C81AE12383219facBb6B6A"       # pancake WETH/cbXRP
MASK = (1 << 160) - 1


def _state(sp=Q96):
    return lambda pool, now: {"sqrtP": sp, "L": 10 ** 20, "fee": 500, "bal0": 1, "bal1": 1, "tick": 0}


def test_sqrtp_slot_by_venue():
    assert v6.sqrtp_slot("uniswap") == 0 and v6.sqrtp_slot("pancake") == 0
    assert v6.sqrtp_slot("slipstream") == 6 and v6.sqrtp_slot("slipstreamN") == 6 and v6.sqrtp_slot("slipstream3") == 6
    assert v6.sqrtp_slot("aerodrome_v2") is None


def test_pool_preds_direction_and_threshold():
    # cbXRP → WETH (Slipstream, cbXRP = token1: продажа поднимает √P → условие «≤») → USDC (Uni, WETH = token0: «≥»)
    hops = [[(P_SLIP, "cbXRP", "WETH", "slipstreamN"), (P_UNI, "WETH", "USDC", "uniswap")]]
    preds = v6.safe_pool_preds(hops, 0.06, 0.003, _state())   # пул залога — 6%, магистральный WETH/USDC — 0.3%
    by = {p["params"]["address"].lower(): p["params"] for p in preds}
    slip, uni = by[P_SLIP.lower()], by[P_UNI.lower()]
    assert slip["op"] == "<=" and slip["slot"] == vt.h32(6) and int(slip["value"], 16) == int(Q96 / math.sqrt(0.94))
    assert uni["op"] == ">=" and uni["slot"] == vt.h32(0) and int(uni["value"], 16) == int(Q96 * math.sqrt(0.997))
    assert int(slip["mask"], 16) == MASK and int(uni["mask"], 16) == MASK


def test_pool_preds_refuse_unknown_or_too_many(monkeypatch):
    assert v6.safe_pool_preds([[("0x" + "11" * 20, "cbXRP", "WETH", "uniswap")]], 0.1, 0.003, _state()) is None
    assert v6.safe_pool_preds([[(P_UNI, "WETH", "USDC", "uniswap")]], 0.1, 0.003, lambda p, n: None) is None
    assert v6.safe_pool_preds([[(P_UNI, "WETH", "USDC", "uniswap")]], 1.0, 0.003, _state()) is None
    monkeypatch.setattr(config, "V6_VT_SAFE_MAX_POOLS", 1, raising=False)
    assert v6.safe_pool_preds([[(P_SLIP, "cbXRP", "WETH", "x"), (P_UNI, "WETH", "USDC", "x")]], 0.1, 0.003,
                              _state()) is None


def test_route_out_at_monotone_and_safe_move(monkeypatch):
    # модель: выход фиксированных ног падает со сдвигом цены пула залога; бисекция находит границу окупаемости
    from core.adapters import morpho_v5_router as R
    st = {P_SLIP.lower(): {"sqrtP": Q96, "L": 10 ** 24, "fee": 500, "bal0": 1, "bal1": 1, "tick": None},
          P_UNI.lower(): {"sqrtP": Q96, "L": 10 ** 24, "fee": 500, "bal0": 1, "bal1": 1, "tick": None}}
    gs = lambda pool, now: st.get(pool.lower())  # noqa: E731
    hops = [[(P_SLIP, "cbXRP", "WETH", "slipstreamN"), (P_UNI, "WETH", "USDC", "uniswap")]]
    o0 = R.route_out_at(hops, [10 ** 18], gs, 0.0, None, 0.0, 0.0)
    o5 = R.route_out_at(hops, [10 ** 18], gs, 0.0, None, 0.05, 0.0)
    assert o0 > 0 and abs(o5 / o0 - 0.95) < 0.002                  # пул залога −5% → выход ≈ −5%
    p = {"route_hops": hops, "route_amts": [10 ** 18]}
    x = v6.safe_move(p, o0 * 0.92, 0.003, gs, None)
    assert 0.07 < x < 0.08                                            # 0.997 × (1 − x) ≈ 0.92
    assert v6.safe_move(p, o0 * 1.01, 0.003, gs, None) == 0.0       # не окупается и без сдвига


def _cand(b, prize, shares=10 ** 12):
    return (b, {"market_id": "0x" + "ab" * 32, "borrow_shares": shares}, None, None, prize)


def _plan_for(c, out=1.10, cap=1.0):
    need = 1000e6
    return {"borrowers": [c[0]], "gas": 1_000_000, "gas_formula": 1_000_000, "usd_raw": 10 ** 6, "cap_frac": cap,
            "route_need": need, "route_out": need * out, "calldata": b"\x01" * 8, "pair": "cbXRP/USDC",
            "mid": "0x" + "ab" * 32, "route_hops": [[(P_SLIP, "cbXRP", "WETH", "slipstreamN"),
                                                    (P_UNI, "WETH", "USDC", "uniswap")]]}


def _safe_env(monkeypatch, out_by=None, cap_by=None):
    from cache import price_cache
    from services import v5_pool_state as ps
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(ps, "get_state", _state())
    monkeypatch.setattr(v6, "_base_wei", lambda: int(0.01e9))
    out_by, cap_by = out_by or {}, cap_by or {}

    def bp(asset, rnd, groups, syms, mult, deadline, cap_used=None):
        (recs,) = groups.values()
        c = next(x for x in CANDS if x[0] == recs[0][0])
        return [_plan_for(c, out_by.get(c[0], 1.10), cap_by.get(c[0], 1.0))]
    monkeypatch.setattr(v6, "_build_plans", bp)
    monkeypatch.setattr(v6, "select", lambda cs, a, b: {"m": [(c[0], c[1]) for c in cs]})
    monkeypatch.setattr(v6, "safe_move", lambda p, floor, mm, *a: 0.06)   # модель ног — в своём тесте


CANDS = [_cand("0xa1", 900.0), _cand("0xa2", 400.0), _cand("0xa3", 80.0), _cand("0xa4", 50.0), _cand("0xvts", 2600.0)]
ATLAS_FAIL = vt.pred_storage("0x" + "bb" * 20, 7, ">=", 5, (1 << 128) - 1)


def test_safe_build_picks_and_guards(monkeypatch):
    _safe_env(monkeypatch, out_by={"0xa2": 1.001})          # 0xa2: продажа не покрывает долг + газ — не ставим
    monkeypatch.setattr(config, "V6_VT_SAFE_MAX", 4, raising=False)
    st = {"asset": "cbXRP", "round": 2459, "cands": CANDS, "vt_build": ({"cbXRP"}, 1.0, 0)}
    ps_ = v6.safe_build(st, {"0xvts"}, ATLAS_FAIL)
    got = [p["borrowers"][0] for p in ps_]
    assert got == ["0xa1", "0xa3"]                          # 0xvts в цепочке, 0xa4 < $60, 0xa2 не окупается
    p = ps_[0]
    assert p["extra_preds"][0] == ATLAS_FAIL               # провал Atlas — первым
    assert p["extra_preds"][1]["params"]["slot"] == vt.h32(v6.morpho_position_slot(CANDS[0][1]["market_id"], "0xa1"))
    assert len(p["extra_preds"]) == 4                       # + 2 пула маршрута
    assert p["safe_f"] == 0.06 and 1.0 <= p["safe_tip_gwei"] <= 150.0


def test_safe_build_skips_capped_route(monkeypatch):
    _safe_env(monkeypatch, cap_by={"0xa1": 0.6})            # роутер не продаёт цель целиком — не ставим
    st = {"asset": "cbXRP", "round": 2459, "cands": CANDS, "vt_build": ({"cbXRP"}, 1.0, 0)}
    assert [p["borrowers"][0] for p in v6.safe_build(st, {"0xvts"}, ATLAS_FAIL)] == ["0xa2", "0xa3"]


def _holder_entries():
    v2_plan = {"borrowers": ["0xvts"], "gas": 2_000_000, "extra_preds": [ATLAS_FAIL], "calldata": b"\x01" * 8,
               "pair": "cbXRP/USDC", "prize": 444.0}
    return [{"nonce": 50, "plan": v2_plan, "hs": ["0xv2"], "landed": False, "tip0": int(100e9), "kind": "vts2", "ub": 1065}]


def test_append_after_chain_with_all_preds(env, monkeypatch):
    _safe_env(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SAFE_SINGLES", True, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.4e18))
    st = _st()
    st.update(asset="cbXRP", round=2459, cands=CANDS, vt_build=({"cbXRP"}, 1.0, 0))
    entries = _holder_entries()
    ctx = {"agg": "0x" + "cc" * 20, "latest": 2459, "ub": 1065, "mode": "unlock"}
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = {"st": st, "acct": _Acct(), "entries": entries, "ctx": ctx}
    try:
        v6._vt_safe_append(st, _Acct(), entries, ctx)
    finally:
        v6._vt_active.clear()
    safe = [e for e in entries if e["kind"] == "safe"]
    assert len(safe) == 3 and entries[0]["kind"] == "vts2"   # за VTS2, последними nonce
    preds = env["sent"][-1]
    assert preds[0] == vt.unlock_predicate(ctx["agg"], 2459) and preds[1] == vt.pred_block("<=", 1065)
    assert ATLAS_FAIL in preds and len(preds) == 6
    assert all(e["tip0"] <= 150e9 + 1 for e in safe)
    assert st["safe_hashes"]


def test_append_needs_vts2_and_flag(env, monkeypatch):
    _safe_env(monkeypatch)
    st = _st()
    st.update(asset="cbXRP", round=2459, cands=CANDS, vt_build=({"cbXRP"}, 1.0, 0))
    ctx = {"agg": "0x" + "cc" * 20, "latest": 2459, "ub": 1065, "mode": "unlock"}
    entries = _holder_entries()
    monkeypatch.setattr(config, "V6_VT_SAFE_SINGLES", False, raising=False)
    v6._vt_safe_append(st, _Acct(), entries, ctx)            # флаг выкл. — как было
    assert len(entries) == 1 and env["sent"] == []
    monkeypatch.setattr(config, "V6_VT_SAFE_SINGLES", True, raising=False)
    entries[0]["kind"] = "mid"                              # нет VTS2 — нет условия провала Atlas
    v6._vt_safe_append(st, _Acct(), entries, ctx)
    assert len(entries) == 1 and env["sent"] == []


def test_append_stops_when_unlocked_or_settling(env, monkeypatch):
    _safe_env(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SAFE_SINGLES", True, raising=False)
    st = _st()
    st.update(asset="cbXRP", round=2459, cands=CANDS, vt_build=({"cbXRP"}, 1.0, 0), unlocked_at=1.0)
    ctx = {"agg": "0x" + "cc" * 20, "latest": 2459, "ub": 1065, "mode": "unlock"}
    entries = _holder_entries()
    v6._vt_safe_append(st, _Acct(), entries, ctx)
    assert len(entries) == 1


def test_resend_safe_nstar_becomes_filler_and_replace_capped(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(v6, "_base_wei", lambda: int(0.01e9))
    st = _st()
    e = {"nonce": 51, "plan": _plan_for(CANDS[0]) | {"extra_preds": [ATLAS_FAIL], "prize": 900.0}, "hs": ["0xs"],
         "landed": False, "tip0": int(15e9), "tip_sent": int(15e9), "max_fee": int(16e9), "kind": "safe", "ub": 1065}
    _Acct.signed.clear()
    monkeypatch.setattr(config, "V6_VT_SAFE_TIP_MAX_GWEI", 20.0, raising=False)
    # продление заменой: ×1.2 = 18 ≤ 20 — уходит со СВОИМИ условиями (не опорная ставка цепочки 100 gwei)
    st["vt_tip_ref"] = int(100e9)
    assert v6._resend(st, _Acct(), [e], [vt.pred_block("<=", 1100)], int(120e9), "renew", replace=True, ub=1100) == 1
    assert _Acct.signed[-1]["maxPriorityFeePerGas"] == int(15e9 * 1.2) + 1
    assert ATLAS_FAIL in env["sent"][-1]
    # следующее продление: 18 × 1.2 > 20 — не шлём (истечёт своим окном)
    n = len(_Acct.signed)
    assert v6._resend(st, _Acct(), [e], [vt.pred_block("<=", 1200)], int(144e9), "renew", replace=True, ub=1200) == 0
    assert len(_Acct.signed) == n
    # переход в N*: пустая tx на её nonce, условий цены/долга больше нет
    assert v6._resend(st, _Acct(), [e], [vt.pred_block(">=", 1150)], int(120e9), "nstar", nstar=True, ub=1160) == 1
    assert e["kind"] == "filler" and e["was_safe"] and _Acct.signed[-1]["gas"] == 21_000


def test_cancel_cap_not_blocked_by_safe(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(config, "V6_VT_CANCEL_MAX_USD", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.0, raising=False)
    tip = int(10e9)
    mk = lambda n, k: {"nonce": n, "hs": [f"0x{n}"], "landed": False, "tip0": tip, "tip_sent": tip,  # noqa: E731
                       "max_fee": tip * 2, "kind": k, "plan": {}}
    pick = {"st": _st(), "acct": _Acct(), "ctx": {}, "entries": [mk(50, "vts2")] + [mk(n, "safe") for n in (51, 52, 53, 54)]}
    _Acct.signed.clear()
    # без одиночек 1 отмена ≈$0.53 < $1; с 4 одиночками ≈$2.6 > $1 — но их доля сверх потолка → отмена уходит
    assert v6._vt_cancel_send(_st(), pick, 50_000.0, [0], wait=False) is True
    assert len(_Acct.signed) == 5


def test_safe_settle_own_book_and_row(monkeypatch):
    from cache import price_cache
    from web3 import Web3
    import db.database as db
    from tg import notifier
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x" + "ee" * 20, raising=False)
    t_liq = "0x" + Web3.keccak(text=v6._T_LIQ).hex().removeprefix("0x")
    data = (1).to_bytes(32, "big") + (1).to_bytes(32, "big") + bytes(64) + (120 * 10 ** 6).to_bytes(32, "big")
    rc = {"gasUsed": hex(800_000), "effectiveGasPrice": hex(int(15e9)), "status": "0x1", "transactionHash": "0xs1",
          "blockNumber": hex(100), "transactionIndex": hex(9),
          "logs": [{"address": "0x" + "ee" * 20, "topics": [t_liq, "0x" + "ab" * 32], "data": "0x" + data.hex()}]}
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: rc)
    rows, msgs = [], []
    monkeypatch.setattr(db, "insert_batch_result", lambda d: rows.append(d))
    monkeypatch.setattr(notifier, "send_direct", lambda t: msgs.append(t))
    from services import owner_sweep_trigger
    monkeypatch.setattr(owner_sweep_trigger, "kick", lambda why: None)
    v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0)
    e = {"nonce": 51, "hs": ["0xs1"], "plan": {"usd_raw": 10 ** 6}, "tip0": int(15e9), "kind": "safe"}
    v6._vt_safe_settle({"asset": "cbXRP", "round": 2459}, e, "u")
    d = v6.vt_day()
    assert rows[0]["path"] == "v6_vt_safe" and rows[0]["n_liq"] == 1 and abs(rows[0]["profit_usd"] - 120.0) < 1e-6
    assert abs(d["safe_gas"] - 800_000 * 15e9 / 1e18 * 2000) < 1e-6 and d["safe_loss"] == 0.0
    assert d["gas_usd"] == 0.0 and d["profit_usd"] == 0.0     # основной счёт VT6 не тронут
    assert msgs and "одиночка за VTS2" in msgs[0]


def test_safe_budget_stop(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_SAFE_DAILY_LOSS_USD", 30.0, raising=False)
    v6._vt_daybook.update(date="")
    v6.vt_day()
    v6.vt_safe_add(31.0, 0.0)
    assert v6.safe_budget_ok() is False
    v6._vt_daybook.update(date="")
    v6.vt_day()
    assert v6.safe_budget_ok() is True


def test_tip_highest_with_tolerance(monkeypatch):
    # SS3: ставка — наибольшая, при которой допуск цены пулов залога ≥ V6_VT_SAFE_MIN_MOVE (бисекция), ≤ доли профита
    _safe_env(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SAFE_MAX", 1, raising=False)
    monkeypatch.setattr(config, "V6_VT_SAFE_MIN_MOVE", 0.04, raising=False)
    need = 1000e6
    # модель: допуск падает с порогом включения (порог = долг + газ по ставке + $1)
    monkeypatch.setattr(v6, "safe_move", lambda p, floor, mm, *a: max(0.0, 0.12 - (floor / 1.01 - need) / 1e6 / 200))
    st = {"asset": "cbXRP", "round": 2459, "cands": CANDS, "vt_build": ({"cbXRP"}, 1.0, 0)}
    (p,) = v6.safe_build(st, {"0xvts"}, ATLAS_FAIL)
    w_pct = 0.6 * 100 / 2000 * 1e18 / (1_000_000 * 0.55) / 1e9      # ≈ 54.5 gwei — доля профита
    assert p["safe_f"] >= 0.04 and 1.0 < p["safe_tip_gwei"] < w_pct
    # газ по ставке на 0.8 лимита: (0.12 − 0.04) × $200 = $16 = 1.6 × tip + $1 → tip ≈ 9.4 gwei
    assert abs(p["safe_tip_gwei"] - 9.37) < 0.3


def test_tip_capped_by_profit_share(monkeypatch):
    _safe_env(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SAFE_MAX", 1, raising=False)
    monkeypatch.setattr(v6, "safe_move", lambda p, floor, mm, *a: 0.10)    # допуск широкий при любой ставке
    st = {"asset": "cbXRP", "round": 2459, "cands": CANDS, "vt_build": ({"cbXRP"}, 1.0, 0)}
    (p,) = v6.safe_build(st, {"0xvts"}, ATLAS_FAIL)
    assert abs(p["safe_tip_gwei"] - 0.6 * 100 / 2000 * 1e18 / (1_000_000 * 0.55) / 1e9) < 0.05


def test_no_single_if_tolerance_short_even_at_floor_tip(monkeypatch):
    _safe_env(monkeypatch)
    monkeypatch.setattr(v6, "safe_move", lambda p, floor, mm, *a: 0.02)    # < 4% при любой ставке
    st = {"asset": "cbXRP", "round": 2459, "cands": CANDS, "vt_build": ({"cbXRP"}, 1.0, 0)}
    assert v6.safe_build(st, {"0xvts"}, ATLAS_FAIL) == []
