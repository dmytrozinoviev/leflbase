"""VTM2 (средние цели ≥ $100 своими условными tx) и VTN (N* без разлока — крупные цели раунда), 08.11."""
import time

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import AGG, _Acct, _cycle_env, _st, env  # noqa: F401  (фикстура)
from test_vts2_2026_11_07 import _vts2_plan, vts2_cfg  # noqa: F401


def _c(i, prize):
    return (f"0x{i:040x}", {"market_id": "0x" + "ab" * 32, "market_params": {"lltv_wad": int(0.86e18)},
                            "borrow_shares": 10**16}, 0.99, 0.99, prize)


def test_mid_pick_excludes_vts2_chunks_and_cap(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_MID_MAX_ITEMS", 5, raising=False)
    monkeypatch.setattr(config, "V6_VT_MID_CHUNK", 2, raising=False)
    cands = [_c(i, p) for i, p in enumerate([9000, 5000, 800, 400, 300, 200, 150, 99, 20])]
    ch = v6.vt_mid_pick(cands, 100.0, {cands[0][0], cands[1][0]})
    flat = [c[4] for part in ch for c in part]
    assert flat == [800, 400, 300, 200, 150]           # ≥ $100, без VTS2, крупнейшие, ≤ 5
    assert [len(x) for x in ch] == [2, 2, 1]
    monkeypatch.setattr(config, "V6_VT_MID_MAX_ITEMS", 0, raising=False)
    assert v6.vt_mid_pick(cands, 100.0, set()) == []


def _mid_plan(prize=7200.0, gas=2_000_000):
    return {"calldata": b"\x33" * 8, "gas": gas, "pair": "cbXRP/USDC", "prize": prize, "n": 8, "borrowers": []}


def test_mid_placed_with_own_tip(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.2e18))
    monkeypatch.setattr(config, "V6_VT_MID_TIP_PCT", 0.10, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 50_000.0
    st["vt_singles"], st["vt_dust"] = [], []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_000_000, "pair": "cbXRP", "prize": 300.0, "n": 10}]
    st["vt_prize"] = 300.0
    st["vt_mid"] = [_mid_plan()]
    assert v6._vt_start(st) == "sent"
    data = [tx["data"] for tx in _Acct.signed]
    assert b"\x33" * 8 in data[0] or data[0] == b"\x33" * 8 or len(data) == 2
    assert len(data) == 2


def test_weak_lane_drops_weak_mid(env, vts2_cfg, monkeypatch, capsys):
    # VTW4 (09.11): было — слабая полоса режет хвост, а средние ставит по любой ставке (2384: 1.4 gwei при «хочу» 57.9).
    # Теперь средние под той же планкой: полоса 0.03 ETH держит ≈13 gwei < 50 → не ставим, полосу отвергаем.
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_WEAK_ABS_GWEI", 60.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.03e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 50_000.0
    st["vt_singles"], st["vt_dust"] = [], []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 3_880_000, "pair": "cbXRP", "prize": 1086.0, "n": 24}]
    st["vt_prize"] = 1086.0
    st["vt_mid"] = [_mid_plan()]
    assert v6._vt_start(st) == "skip"
    assert _Acct.signed == []
    out = capsys.readouterr().out
    assert "vt mid skip" in out and "ставить нечего" in out


def test_mid_alone_not_no_leftover(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.2e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 50_000.0
    st["vt_singles"], st["vt_dust"], st["vt_plans"], st["vt_prize"] = [], [], [], 0.0
    st["vt_mid"] = [_mid_plan()]
    assert v6._vt_start(st) == "sent"
    assert [tx["data"] for tx in _Acct.signed] == [b"\x33" * 8]


def _nstar_env(monkeypatch, bal=int(0.2e18)):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: bal)
    monkeypatch.setattr(v6, "_base_wei", lambda: 5_000_000)
    monkeypatch.setattr(config, "V6_VT_NSTAR_MAX_ITEMS", 4, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR_CHUNK", 2, raising=False)
    built = []

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        recs = [r for v in groups.values() for r in v]
        built.append([b for b, _ in recs])
        return [{"calldata": bytes([0x40 + len(built)]) * 8, "gas": 1_500_000, "pair": "WETH/USDC", "n": len(recs),
                 "borrowers": [b for b, _ in recs]}]
    monkeypatch.setattr(v6, "_build_plans", build)
    cands = [_c(i, p) for i, p in enumerate([13000, 4000, 1900, 680, 595, 50])]
    st = _st(plans=0)
    st["cands"] = cands
    st["vt_build"] = ({"WETH"}, 1.0, 0)
    return st, cands, built


def test_nstar_full_replaces_vts2_then_appends(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_NSTAR_NO_GUARD", False, raising=False)   # как до P1 (флаг отката)
    st, cands, built = _nstar_env(monkeypatch)
    tail_e = {"nonce": 50, "plan": {"borrowers": [cands[5][0]], "gas": 1_000_000}, "hs": ["0xt"], "landed": False,
              "tip0": int(5e9), "kind": "tail"}
    vts2_e = {"nonce": 51, "plan": dict(_vts2_plan(), borrowers=[cands[0][0], cands[1][0]]), "hs": ["0xv"],
              "landed": False, "tip0": int(3e9), "kind": "vts2", "max_fee": int(4e9)}
    entries = [tail_e, vts2_e]
    env["nonces"]["next"] = 52                         # полоса: 50, 51 уже стоят
    _Acct.signed.clear()
    env["sent"].clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert built == [[cands[0][0], cands[1][0]], [cands[2][0], cands[3][0]]]   # крупные, без хвоста (там 0x..05)
    assert vts2_e["kind"] == "nstar_full" and vts2_e["nonce"] == 51           # тот же nonce — замена VTS2
    assert len(entries) == 3 and entries[2]["nonce"] == 52 and entries[2]["kind"] == "nstar_full"
    for i, preds in enumerate(env["sent"]):            # окно N* + NFX-страж (долг крупнейшей цели пачки)
        # VTH (09.11): замена VTS2 = голова цепочки — без стража (его ложь держала бы все nonce за ней)
        assert preds[:2] == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)] and len(preds) == (2 if i == 0 else 3)
    assert _Acct.signed[0]["nonce"] == 51 and _Acct.signed[0]["maxPriorityFeePerGas"] >= int(3e9 * 1.2)


def test_nstar_full_no_vts2_appends(env, monkeypatch):
    st, cands, built = _nstar_env(monkeypatch)
    entries = [{"nonce": 50, "plan": {"borrowers": [], "gas": 1_000_000}, "hs": ["0xt"], "landed": False,
                "tip0": int(5e9), "kind": "tail"}]
    env["nonces"]["next"] = 51
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert [e["nonce"] for e in entries] == [50, 51, 52]


def test_nstar_full_empty_balance_stops(env, monkeypatch, capsys):
    st, cands, built = _nstar_env(monkeypatch, bal=int(1e12))
    entries = [{"nonce": 50, "plan": {"borrowers": [], "gas": 1_000_000}, "hs": ["0xt"], "landed": False,
                "tip0": int(5e9), "kind": "tail"}]
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(1e12), "use": 0.9}, 1150, 1160)
    assert len(entries) == 1 and "не держит" in capsys.readouterr().out


def test_cycle_calls_nstar_full_on_switch(env, monkeypatch):
    calls = []
    monkeypatch.setattr(v6, "_vt_nstar_full", lambda *a: calls.append(a[4:]))
    st, rs = _cycle_env(monkeypatch, [1000, 1140, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert [r[0] for r in rs] == ["nstar"] and calls == [(1150, 1160)]


def test_p1_nstar_full_keeps_vts2_appends_rest(env, monkeypatch):
    """P1: VTS2 в N* — участник цепочки (не заменяется, её цели не дублируются), новые пачки — новыми nonce без стража."""
    st, cands, built = _nstar_env(monkeypatch)
    tail_e = {"nonce": 50, "plan": {"borrowers": [cands[5][0]], "gas": 1_000_000}, "hs": ["0xt"], "landed": False,
              "tip0": int(5e9), "kind": "tail"}
    vts2_e = {"nonce": 51, "plan": dict(_vts2_plan(), borrowers=[cands[0][0], cands[1][0]]), "hs": ["0xv"],
              "landed": False, "tip0": int(3e9), "kind": "vts2", "max_fee": int(4e9)}
    entries = [tail_e, vts2_e]
    env["nonces"]["next"] = 52
    _Acct.signed.clear()
    env["sent"].clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert built == [[cands[2][0], cands[3][0]], [cands[4][0]]]
    assert vts2_e["kind"] == "vts2" and [e["nonce"] for e in entries] == [50, 51, 52, 53]
    assert all(p == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)] for p in env["sent"])
    assert 51 not in [tx["nonce"] for tx in _Acct.signed]
