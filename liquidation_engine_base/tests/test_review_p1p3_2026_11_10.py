"""Ревью 10.11 (docs/fixes/2026-11-10_FULL_REVIEW_POUR_READINESS.md): P1 — N* без стражей, VTS2-голова продлевается;
P2 — общая ёмкость роутера на цепочку раунда; P3 — очередь полосы, повтор захода в N*, быстрая отмена ложной головы."""
import threading
import time

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)
from test_vts2_2026_11_07 import vts2_cfg  # noqa: F401  (фикстура)

BLOCK_PREDS = [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)]


# ── P1: реплей WETH 12517 (08.11 21:56, N* без разлока) ─────────────────────────────────────────────────

def _c(i, p):
    return ("0x%040x" % (i + 1), {"market_id": "0x" + "8f" * 32, "borrow_shares": 10**18,
                                  "market_params": {"lltv_wad": int(0.86e18)}}, 1.0, 0.99, float(p))


def _round_12517(monkeypatch):
    """Книга раунда (151 цель $96.6k, топ по журналу) и планы как в _on_round; лимиты газа формулы GLS2."""
    prizes = ([26035, 20953, 9500, 6200, 4300] + [2600, 2100, 1700, 1400, 1150, 900, 800, 700, 600, 520, 450, 400,
                                                   350, 300, 260, 220]
              + [180, 150, 130, 115, 105] + [95 - i * 3 for i in range(24)] + [9 - i * 0.3 for i in range(24)])
    cands = [_c(i, p) for i, p in enumerate(prizes)]
    pd = {x[0]: x[4] for x in cands}

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        recs = [r for v in groups.values() for r in v]
        n = len(recs)
        gas = int(0.8 * (500_000 + 60_000 * n + (900_000 if n <= 5 else 1_300_000)))
        return [{"calldata": b"\x01" * 400, "gas": gas, "pair": "WETH/USDC", "n": n, "mid": "0x" + "8f" * 32,
                 "usd_raw": 10**6, "borrowers": [b for b, _ in recs]}]
    monkeypatch.setattr(v6, "_build_plans", build)

    def mk(cs, guard=True):
        out = []
        for p in build("WETH", 12517, v6.select(cs, 0, len(cs)), {"WETH"}, 1.0, 0):
            p["prize"] = sum(pd[b] for b in p["borrowers"])
            if guard:
                v6.guard_pred(p, cs)
            out.append(p)
        return out
    left, dust_c = v6.vt_split_dust(cands, 100.0, 24)
    same, tgt, prize_s = v6.vts2_pick(cands)
    v2 = mk(same, guard=False)[0]
    v2["prize"] = prize_s
    v2["extra_preds"] = [v6.vts2_predicate(tgt[1]["market_id"], tgt[0], tgt[1]["borrow_shares"])]
    v2["vts2_target"] = (tgt[0], tgt[4])
    mids = []
    for ch in v6.vt_mid_pick(cands, 100.0, set(v2["borrowers"])):
        mids += mk(ch)
    st = _st(round_=12071)
    st.update({"vt_vts2": v2, "vt_mid": mids, "cands": cands, "vt_build": ({"WETH"}, 1.0, 0), "prize": sum(prizes),
               "vt_plans": mk(left), "vt_prize": sum(x[4] for x in left) + sum(x[4] for x in dust_c),
               "vt_singles": [], "vt_dust": mk(dust_c, guard=False), "vt_nstar_direct": True})
    return st


def test_p1_replay_12517_chain_has_only_block_conditions(env, vts2_cfg, monkeypatch, capsys):
    from cache import gas_cache, price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(gas_cache, "get_gas_price", lambda: 0.01)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.1847e18))
    monkeypatch.setattr(config, "V6_VT_NSTAR_MAX_ITEMS", 16, raising=False)
    monkeypatch.setattr(config, "V6_VT_MID_MAX_ITEMS", 16, raising=False)
    st = _round_12517(monkeypatch)
    env["sent"].clear()
    _Acct.signed.clear()
    assert v6._vt_start(st) == "sent"
    entries, ctx = env["watch"][-1]
    kinds = [e["kind"] for e in entries]
    # CB: в N* головой — средние (верх 12517 забрали одиночки по 2222 gwei, средние — пачка по 8.2), VTS2 — последней
    assert kinds[0] == "mid" and kinds[-1] == "vts2"
    # исполнение: каждая следующая tx покрыта балансом после ожидаемых трат предыдущих (все легли целиком)
    bal, spent = int(0.1847e18), 0
    for tx in sorted(_Acct.signed, key=lambda t: t["nonce"]):
        assert bal - spent >= tx["gas"] * tx["maxFeePerGas"]
        spent += int(tx["gas"] * 0.9) * (10_000_000 + tx["maxPriorityFeePerGas"])
    mids = [tx["maxPriorityFeePerGas"] for tx in sorted(_Acct.signed, key=lambda t: t["nonce"])[:2]]
    assert all(t > int(8.2e9) for t in mids)                           # обе пачки средних выше 0xd9d8 (8.2 gwei)
    assert all(p == BLOCK_PREDS for p in env["sent"])                  # ни стража, ни условия VTS2
    n0 = len(entries)
    v6._vt_nstar_full(st, _Acct(), entries, ctx, 1150, 1160)
    out = capsys.readouterr().out
    assert "не держит замену" not in out and "после цепочки" not in out
    assert [e["kind"] for e in entries[:n0]] == kinds                   # VTS2 не заменена
    assert all(p == BLOCK_PREDS for p in env["sent"])
    assert all(tx["gas"] * tx["maxFeePerGas"] <= int(0.1847e18 * 0.9) + 10**12 for tx in _Acct.signed)


def test_cb_off_keeps_vts2_head(env, vts2_cfg, monkeypatch):
    from cache import gas_cache, price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(gas_cache, "get_gas_price", lambda: 0.01)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.1847e18))
    monkeypatch.setattr(config, "V6_VT_CHAIN_BUDGET", False, raising=False)
    st = _round_12517(monkeypatch)
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][0][0]["kind"] == "vts2"                    # как до CB


def test_cb_unlock_mode_untouched(env, vts2_cfg, monkeypatch):
    """CB — только в N*: в обычной постановке (до разлока) VTS2 головой, ставки — от полного баланса каждой."""
    from cache import gas_cache, price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(gas_cache, "get_gas_price", lambda: 0.01)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.1847e18))
    st = _round_12517(monkeypatch)
    st.pop("vt_nstar_direct")
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][0][0]["kind"] == "vts2" and "vt_cb_spent" not in st


def test_cb_rival_model():
    assert v6.rival_bar_wei(20_000, 2200.0) > int(1000e9)              # верх — киты (12517: 2222 gwei)
    assert v6.rival_bar_wei(300, 2200.0) < int(20e9)                   # средние — дёшево
    p = {"borrowers": ["a", "b"], "cap_frac": 0.5}
    assert v6.winnable_usd(p, int(30e9), {"a": 20_000.0, "b": 300.0}, 2200.0) == 150.0


def test_cb_nstar_full_uses_rest_of_budget(env, monkeypatch, capsys):
    """Добор VTN в N*: стоящая цепочка уже тратит почти весь бюджет — новые пачки только по остатку (≈1 gwei)."""
    from test_vtm2_vtn_2026_11_08 import _nstar_env
    st, cands, built = _nstar_env(monkeypatch, bal=int(0.05e18))
    heavy = {"nonce": 50, "plan": {"borrowers": [], "gas": 2_000_000, "prize": 5000.0}, "hs": ["0xt"],
             "landed": False, "tip0": int(24e9), "tip_sent": int(24e9), "kind": "mid", "no_guard": True}
    entries = [heavy]                                                  # 2M × 0.9 × 24 gwei ≈ 0.043 из 0.045
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.05e18), "use": 0.9}, 1150, 1160)
    assert len(entries) > 1 and all(tx["maxPriorityFeePerGas"] < int(2e9) for tx in _Acct.signed)
    monkeypatch.setattr(config, "V6_VT_CHAIN_BUDGET", False, raising=False)   # без CB — от полного баланса
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), [dict(heavy)], {"bal": int(0.05e18), "use": 0.9}, 1150, 1160)
    assert max(tx["maxPriorityFeePerGas"] for tx in _Acct.signed) > int(5e9)


def test_p1_legacy_flag_keeps_guards(env, vts2_cfg, monkeypatch):
    from cache import gas_cache, price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(gas_cache, "get_gas_price", lambda: 0.01)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.1847e18))
    monkeypatch.setattr(config, "V6_VT_NSTAR_NO_GUARD", False, raising=False)
    st = _round_12517(monkeypatch)
    env["sent"].clear()
    assert v6._vt_start(st) == "sent"
    assert any(len(p) == 3 for p in env["sent"])                       # стражи на месте (как до P1)


# ── P1 (Н7): VTS2-голова переживает продление ───────────────────────────────────────────────────────────

def _chain(tip_v=int(100e9)):
    v2 = {"nonce": 50, "plan": {"calldata": b"\x22" * 8, "gas": 1_500_000, "prize": 20_000.0, "n": 5,
                                "extra_preds": [vt.pred_block(">=", 7)]},
          "hs": ["0xv"], "landed": False, "tip0": tip_v, "tip_sent": tip_v, "max_fee": tip_v + 20_000_000,
          "kind": "vts2", "ub": 1065}
    mid = {"nonce": 51, "plan": {"calldata": b"\x33" * 8, "gas": 1_500_000, "prize": 3_000.0, "n": 8},
           "hs": ["0xm"], "landed": False, "tip0": int(20e9), "tip_sent": int(20e9), "max_fee": int(20.02e9),
           "kind": "mid", "ub": 1065}
    return v2, mid


def test_p1_renew_replaces_vts2_head(env, monkeypatch):
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.5e18))
    v2, mid = _chain()
    st = _st()
    st["vt_tip_ref"] = int(20e9)
    _Acct.signed.clear()
    env["sent"].clear()
    n = v6._resend(st, _Acct(), [v2, mid], [vt.pred_block("<=", 1130)], int(24e9), "renew", replace=True, ub=1130)
    assert n == 2 and [tx["nonce"] for tx in _Acct.signed] == [50, 51]
    assert _Acct.signed[0]["maxPriorityFeePerGas"] == int(100e9 * 1.2) + 1
    assert v2["ub"] == 1130 and not v2.get("stale")
    assert env["sent"][0][-1] == vt.pred_block(">=", 7)                # условие VTS2 сохранено (до N*)


def test_p1_renew_vts2_no_room_goes_stale(env, monkeypatch):
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.16e18))    # 1.5M × 120 gwei = 0.18 > 0.144
    v2, mid = _chain()
    st = _st()
    st["vt_tip_ref"] = int(20e9)
    _Acct.signed.clear()
    v6._resend(st, _Acct(), [v2, mid], [vt.pred_block("<=", 1130)], int(24e9), "renew", replace=True, ub=1130)
    assert [tx["nonce"] for tx in _Acct.signed] == [51] and v2["stale"]


def test_p1_nstar_switch_vts2_no_room_filler(env, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.16e18))
    v2, mid = _chain()
    st = _st()
    st["prize"] = 50_000.0
    st["vt_tip_ref"] = int(20e9)
    _Acct.signed.clear()
    env["sent"].clear()
    v6._resend(st, _Acct(), [v2, mid], BLOCK_PREDS, int(24e9), "nstar", replace=True, ub=1160, nstar=True)
    fill = _Acct.signed[0]
    assert fill["nonce"] == 50 and fill["gas"] == 21_000 and fill["to"] == _Acct.address
    assert v2["kind"] == "filler" and v2["plan"]["borrowers"] == []    # цели VTS2 добирает nstar_full
    assert env["sent"][1] == BLOCK_PREDS                               # средние — без стража
    assert "vt filler" in capsys.readouterr().out


# ── P2: общая ёмкость роутера на цепочку ────────────────────────────────────────────────────────────────

POOL_A = "0x" + "a1" * 20
POOL_B = "0x" + "b2" * 20


def _router(monkeypatch, cap_a=60_000, cap_b=40_000):
    from core.adapters import morpho_v5_router as router
    from services import v5_pool_state as ps
    calls = []

    def plan_split(coll, debt, amount, rpc, gpu, get_state, now, get_ticks=None):
        calls.append(amount)
        a = min(amount, cap_a)
        b = min(max(0, amount - a), cap_b)
        legs = [{"amount": x, "hops": [(p, coll, debt, "v")], "out": 0.0, "gas": 300_000}
                for x, p in ((a, POOL_A), (b, POOL_B)) if x > 0]
        return {"seized": a + b, "legs": legs, "gas": 100_000 + 300_000 * len(legs)}
    monkeypatch.setattr(router, "plan_split", plan_split)
    monkeypatch.setattr(ps, "tick_mode", lambda: "off")
    monkeypatch.setattr(config, "token_address", lambda s: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    monkeypatch.setattr(config, "V6_SEIZED_CAP_FRAC", 1.0, raising=False)
    return calls


def _rec():
    return {"market_id": "0x" + "ab" * 32, "market_params": {"lltv_wad": int(0.86e18)}, "oracle_price": 10**36,
            "collateral_symbol": "cbXRP", "debt_symbol": "USDC"}


def test_p2_chain_shares_route_capacity(monkeypatch):
    calls = _router(monkeypatch)
    size = {}
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: sum(size[b] for b, _ in recs))
    used: dict = {}
    r = _rec()
    size.update({"b1": 50_000, "b2": 30_000, "b3": 50_000, "b4": 10_000})
    f1 = v6.fit_route([("b1", r)], r, 10**36, used)                    # VTS2: пулы нетронуты, ёмкости хватает
    assert f1["max_seized"] == 0 and used[("cbXRP", "USDC")]["amt"] == 50_000
    f2 = v6.fit_route([("b2", r)], r, 10**36, used)                    # средние: план на 80k, ноги — приращение
    assert calls[-1] == 80_000 and f2["max_seized"] == 0
    assert len(f2["legs"]) == 2 and f2["legs"][0][0] == 10_000 * 10_000 // 30_000   # A +10k, B +20k
    f3 = v6.fit_route([("b3", r)], r, 10**36, used)                    # хвост: осталось 20k из 50k → V7 потолок
    assert f3["max_seized"] == 20_000 and abs(f3["cap_frac"] - 0.4) < 1e-9
    assert [h[1] for _bps, hops in f3["legs"] for h in hops] == [POOL_B]
    assert used[("cbXRP", "USDC")]["closed"]
    f4 = v6.fit_route([("b4", r)], r, 10**36, used)                    # пыль: ёмкость исчерпана
    assert f4 == {"spent": True, "seized": 10_000}


def test_p2_binding_capacity_closes_route(monkeypatch):
    """Форк 2398: первая пачка урезана ёмкостью → остаток не наш (конкуренты в блоке разлока), вторая не строится."""
    _router(monkeypatch)
    monkeypatch.setattr(config, "V6_SEIZED_CAP_FRAC", 0.6, raising=False)
    size = {"b1": 150_000, "b2": 5_000}
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: sum(size[b] for b, _ in recs))
    used: dict = {}
    r = _rec()
    f1 = v6.fit_route([("b1", r)], r, 10**36, used)
    assert f1["max_seized"] == 60_000                                  # 100k ёмкости × 0.6
    assert v6.fit_route([("b2", r)], r, 10**36, used)["spent"]


def test_p2_without_budget_each_batch_sees_fresh_pools(monkeypatch):
    _router(monkeypatch)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 50_000)
    r = _rec()
    for _ in range(3):
        assert v6.fit_route([("b", r)], r, 10**36)["max_seized"] == 0   # как до P2


def test_p2_build_plans_skips_spent(monkeypatch, capsys):
    _router(monkeypatch, cap_a=10_000, cap_b=0)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 10_000)
    monkeypatch.setattr(v6, "encode_batch", lambda *a: b"\x00")
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, r: int(usd * 1e6))
    r = dict(_rec(), market_params={"loanToken": "0x" + "11" * 20, "collateralToken": "0x" + "22" * 20,
                                    "oracle": "0x" + "33" * 20, "irm": "0x" + "44" * 20, "lltv_wad": int(0.86e18)})
    used: dict = {}
    assert len(v6._build_plans("cbXRP", 1, {"m": [("b1", r)]}, {"cbXRP"}, 1.0, 0, cap_used=used)) == 1
    assert v6._build_plans("cbXRP", 1, {"m": [("b2", r)]}, {"cbXRP"}, 1.0, 0, cap_used=used) == []
    assert "исчерпана цепочкой" in capsys.readouterr().out


# ── P3: очередь полосы, повтор N*, снятие ложной головы ────────────────────────────────────────────────

def _wait_for(cond, sec=3.0):
    t = time.time() + sec
    while time.time() < t:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_p3_busy_round_waits_and_takes_freed_lane(env, monkeypatch, capsys):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_WAIT_QUEUE", True, raising=False)
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 30)
    v6._vt_waiting.clear()
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    st = _st(plans=1)
    st["prize"] = 13_000.0
    assert v6._vt_start(st) == "skip"
    assert ("WETH", 12071) in v6._vt_waiting
    v6._vt_pending.clear()                                             # держатель снят (_vt_drop)
    v6._vt_wake()
    assert _wait_for(lambda: st.get("vt") == "sent")
    assert _wait_for(lambda: not v6._vt_waiting)
    out = capsys.readouterr().out
    assert "vt wait WETH" in out and "→ sent" in out


def test_p3_waiter_dropped_on_unlock(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_WAIT_QUEUE", True, raising=False)
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 30)
    v6._vt_waiting.clear()
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    st = _st(plans=1)
    assert v6._vt_start(st) == "skip"
    st["unlocked_at"] = time.time()
    assert _wait_for(lambda: not v6._vt_waiting)
    assert env["sent"] == []
    v6._vt_pending.clear()


def test_p3_nstar_reenter_retries_busy_lane(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_WAIT_QUEUE", True, raising=False)
    monkeypatch.setattr(bt, "t", lambda n: time.time() + (1.5 if n > 1150 else -1))
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    threading.Timer(0.3, v6._vt_pending.clear).start()
    st = _st(plans=1)
    st["prize"] = 50_000.0
    v6._vt_nstar_reenter(st)
    assert st.get("vt") == "sent" and env["sent"][-1] == BLOCK_PREDS


def test_p3_fast_cancel_dead_chain_for_waiter(env, monkeypatch, capsys):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_FINISH_POLL_SEC", 0.05, raising=False)
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 3)
    state = {"n": 50}
    monkeypatch.setattr(vt, "chain_nonce", lambda a: state["n"])
    monkeypatch.setattr(vt, "settle", lambda a, ns: ([50, 51], [], True))
    monkeypatch.setattr(v6, "_rpc", lambda *a: None)
    cancels = []

    def fake_cancel(st_new, pick, prize, box, wait=True):
        cancels.append((st_new["asset"], prize, wait))
        box[0] = 2
        state["n"] = 52                                                # пустые tx легли — счётчик прошёл
        return True
    monkeypatch.setattr(v6, "_vt_cancel_send", fake_cancel)
    w_st = _st(round_=999)
    w_st["asset"] = "cbXRP"
    v6._vt_waiting.clear()
    v6._vt_waiting[("cbXRP", 999)] = {"st": w_st, "prize": 94_900.0, "ev": threading.Event()}
    st = _st()
    st["unlocked_at"] = time.time() - 5
    entries = [{"nonce": 50, "hs": ["0x1"], "landed": False}, {"nonce": 51, "hs": ["0x2"], "landed": False}]
    v6._vt_finish(st, _Acct(), entries, {"released": True, "ub_last": 1100})
    assert cancels == [("cbXRP", 94_900.0, False)]
    assert v6._vt_waiting[("cbXRP", 999)]["ev"].is_set()               # полоса свободна → ожидающий разбужен
    assert "vt fast cancel" in capsys.readouterr().out
    v6._vt_waiting.clear()


def test_p3_no_fast_cancel_without_waiter(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_FINISH_POLL_SEC", 0.05, raising=False)
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 1.4)          # окно почти кончилось — цикл короткий
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(vt, "settle", lambda a, ns: ([], [50], True))
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: hex(2000) if m == "eth_blockNumber" else None)
    called = []
    monkeypatch.setattr(v6, "_vt_cancel_send", lambda *a, **k: called.append(1))
    v6._vt_waiting.clear()
    st = _st()
    st["unlocked_at"] = time.time() - 5
    v6._vt_finish(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], {"released": True, "ub_last": 1100})
    assert called == []


# ── P4 (Н3, cbXRP 2355): один страж цепочки на самой мелкой цели средних, только на глубоком рынке ──────────────

def _p4_round(monkeypatch, cap_frac_vts2=1.0, p4=True):
    from cache import price_cache
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(config, "V6_SIBLING_DEDUP", False, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFTOVER_MAX_USD", 100.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_MAX", 0, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_MIN_USD", 500.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_MID_MAX_ITEMS", 16, raising=False)
    monkeypatch.setattr(config, "V6_VT_MID_CHUNK", 8, raising=False)
    monkeypatch.setattr(config, "V6_VT_P4", p4, raising=False)
    monkeypatch.setattr(config, "V6_VT_P4_MID_MAX_ITEMS", 24, raising=False)
    monkeypatch.setattr(config, "MORPHO_BLUE_ADDRESS", "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb", raising=False)
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "standing_enabled", lambda: False)
    monkeypatch.setattr(v6, "_skip_top", lambda: 0)
    monkeypatch.setattr(v6, "_arm_summary", lambda st: None)
    monkeypatch.setattr(price_cache, "get_applied_oracle_price", lambda a, max_age_s=0: 1.0)
    calls = {"n": 0}

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        calls["n"] += 1
        bs = [b for recs in groups.values() for b, _ in recs]
        return [{"calldata": b"\x01", "gas": 1_500_000, "pair": "WETH/USDC", "mid": "m" * 10, "n": len(bs),
                 "gate": False, "legs": 1, "borrowers": bs, "cap_frac": cap_frac_vts2 if calls["n"] == 1 else 1.0}]
    monkeypatch.setattr(v6, "_build_plans", build)
    seen = {}
    monkeypatch.setattr(v6, "_vt_start", lambda st: seen.update(st) or "sent")
    prizes = [9000, 8000, 6000, 5000, 4000] + [3000 - 100 * i for i in range(26)] + [60, 40, 20]
    recs = [(f"0x{i + 1:040x}", {"market_id": "0x" + "ab" * 32, "market_params": {"lltv_wad": 1},
                                 "borrow_shares": 10**16}, 0.99, 0.99, float(p)) for i, p in enumerate(prizes)]
    v6._on_round({"asset": "WETH", "round": 12600, "n_star": 100, "t_star": time.time() + 30, "price": 1.0,
                  "ev_block": 0}, recs)
    return seen, recs


def test_p4_deep_market_one_guard_on_smallest_mid(monkeypatch):
    v6._vt_daybook.update(date="", p4_loss=0.0)
    seen, recs = _p4_round(monkeypatch)
    assert seen["p4"] and sum(p["mid_items"] for p in seen["vt_mid"]) == 24            # средние до 24
    low = min((r for r in recs if r[0] in {b for p in seen["vt_mid"] for b in p["borrowers"]}), key=lambda r: r[4])
    assert seen["p4_guard_target"][0] == low[0]                                        # самая мелкая цель средних
    assert seen["vt_chain_guard"] == v6.vts2_predicate("0x" + "ab" * 32, low[0], 10**16)
    for p in [seen["vt_vts2"]] + seen["vt_mid"] + seen["vt_plans"]:
        assert p.get("extra_preds") == [] and "guard" not in p                         # у остальных — без стражей


def test_p4_thin_market_as_before(monkeypatch):
    seen, _ = _p4_round(monkeypatch, cap_frac_vts2=0.3)                               # ёмкость урезала VTS2
    assert not seen["p4"] and seen["vt_chain_guard"] is None
    assert sum(p["mid_items"] for p in seen["vt_mid"]) == 16                           # как было
    assert all(p.get("extra_preds") for p in seen["vt_mid"])                           # свои стражи
    assert seen["vt_vts2"]["extra_preds"]


def test_p4_off_and_budget(monkeypatch):
    seen, _ = _p4_round(monkeypatch, p4=False)
    assert not seen["p4"] and sum(p["mid_items"] for p in seen["vt_mid"]) == 16
    monkeypatch.setattr(config, "V6_VT_P4_DAILY_LOSS_USD", 150.0, raising=False)
    v6._vt_daybook.update(date="", p4_loss=0.0)
    v6.vt_day_add(160.0, 0.0, p4=True)
    assert not v6.p4_budget_ok()
    seen, _ = _p4_round(monkeypatch)
    assert not seen["p4"]
    v6._vt_daybook.update(date="", p4_loss=0.0)


def test_p4_guard_only_on_head(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.2e18))
    g = vt.pred_storage("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb", 7, ">=", 1, (1 << 128) - 1)
    st = _st(plans=0)
    st.update({"prize": 50_000.0, "vt_singles": [], "vt_dust": [], "vt_prize": 300.0, "p4": True,
               "vt_chain_guard": g, "p4_guard_target": ("0x" + "77" * 20, 120.0),
               "vt_plans": [{"calldata": b"\x09", "gas": 2_000_000, "pair": "X", "prize": 300.0, "n": 10,
                             "extra_preds": []}],
               "vt_mid": [{"calldata": b"\x33", "gas": 2_000_000, "pair": "X", "prize": 2000.0, "n": 8, "borrowers": [],
                           "extra_preds": []}]})
    env["sent"].clear()
    _Acct.signed.clear()
    assert v6._vt_start(st) == "sent"
    assert env["sent"][0][-1] == g and all(g not in p for p in env["sent"][1:])
    # P4: ставка средних — 20% приза (была 10%)
    entries, _ctx = env["watch"][-1]
    mid_tip = next(e["tip0"] for e in entries if e["kind"] == "mid")
    monkeypatch.setattr(config, "V6_VT_P4_MID_TIP_PCT", 0.10, raising=False)
    env["watch"].clear()
    v6._vt_pending.clear()
    assert v6._vt_start(st) == "sent"
    assert mid_tip > next(e["tip0"] for e in env["watch"][-1][0] if e["kind"] == "mid")
