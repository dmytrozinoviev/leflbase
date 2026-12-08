"""VGE (17.11): лимит газа VT2G = eth_estimateGas × mult при сборке, с подтверждением Liquidate через eth_simulateV1.
Проба VT2G-GAS: формула недобирала газ у cbETH через Pancake ($27–29k, est 1.56–2.07M > лимита 1.50–1.80M)."""
import pytest
from web3 import Web3

import config
from workers import v6_batch as v6
from workers import vt2_transmit as v2

MID = "0x" + "11" * 32
BOR = "0x" + "22" * 20
LANE = "0x16a8bF8cE317974ab660082E82283319321b91B2"
ORC = "0x" + "33" * 20
V7 = "0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44"
T_SKIP = "0x" + Web3.keccak(text=v6._T_SKIP).hex().removeprefix("0x")
T_LIQ = "0xa4946ede" + "00" * 28


def _rec():
    return {"market_id": MID, "oracle_price": 3000 * 10 ** 24, "collateral_symbol": "cbETH", "debt_symbol": "USDC",
            "market_params": {"oracle": ORC, "loanToken": "0x1", "collateralToken": "0x2", "irm": "0x3",
                              "lltv_wad": 86 * 10 ** 16}}


def _plan():
    return {"calldata": b"\x01\x02", "gas": 1_648_700, "to": V7, "pair": "cbETH/USDC",
            "route_hops": [[("0xpancake", "0xt")]]}


def _sim(logs, status="0x1", used=1_695_333):
    return [{"calls": [{"status": status, "gasUsed": hex(used), "logs": logs}]}]


def _liq():
    return {"address": config.MORPHO_BLUE_ADDRESS, "topics": [T_LIQ]}


@pytest.fixture
def rpc(monkeypatch):
    st = {"sim": (_sim([_liq()]), None), "est": (hex(1_806_968), None), "calls": []}

    def fake(method, params):
        st["calls"].append((method, params))
        return st["sim"] if method == "eth_simulateV1" else st["est"]
    monkeypatch.setattr(v2, "_est_rpc", fake)
    monkeypatch.setattr(config, "VT2G_GAS_EST_MULT", 1.2, raising=False)
    return st


def test_limit_is_estimate_times_mult_and_oracle_overridden(rpc):
    lim, est, used = v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE)
    assert est == 1_806_968 and used == 1_695_333
    assert lim == int(1_806_968 * 1.2) > _plan()["gas"]          # случай пробы: формула 1.65M < нужного 1.81M
    m, p = rpc["calls"][1]
    assert m == "eth_estimateGas" and p[0]["from"] == LANE and p[0]["to"] == V7 and p[0]["data"] == "0x0102"
    code = p[2][ORC]["code"]
    assert int(code[4:68], 16) == int(3000 * 10 ** 24 * 0.99)     # цена порога (коллатераль ×ratio)


def test_skipped_batch_is_not_a_gas_measurement(rpc):
    rpc["sim"] = (_sim([_liq(), {"address": V7, "topics": [T_SKIP]}], used=90_000), None)
    r = v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE)
    assert r[0] is None and r[1].startswith("revert") and "BatchSkipped" in r[1]
    assert [c[0] for c in rpc["calls"]] == ["eth_simulateV1"]     # estimate не спрашиваем


def test_no_liquidation_or_failed_status_skips(rpc):
    rpc["sim"] = (_sim([]), None)
    assert v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE)[1].startswith("revert")
    rpc["sim"] = (_sim([_liq()], status="0x0"), None)
    assert v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE)[1].startswith("revert")


def test_rpc_failure_and_nonsense_estimate_skip(rpc):
    rpc["sim"] = (None, "rpc: timeout")
    assert v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE) == (None, "rpc: timeout")
    rpc["sim"] = (_sim([_liq()]), None)
    rpc["est"] = (hex(100_000), None)                              # est < used — узлу не верим
    assert v2.g_gas_limit(_plan(), _rec(), "cbETH", 0.99, LANE)[1].startswith("rpc")


def test_est_rpc_revert_is_verdict_rpc_error_falls_through(monkeypatch):
    from services import validity_tx as vt
    seq = []

    class R:
        def __init__(self, d):
            self.d = d

        def json(self):
            return self.d

    def post(url, json=None, timeout=None):
        seq.append(url)
        if url == "a":
            raise TimeoutError()
        if url == "b":
            return R({"error": {"message": "rate limited"}})
        return R({"error": {"message": "execution reverted"}})
    monkeypatch.setattr(vt._session, "post", post)
    monkeypatch.setattr(config, "VT2G_GAS_EST_RPCS", "a, b, c, d", raising=False)
    res, err = v2._est_rpc("eth_estimateGas", [])
    assert res is None and err.startswith("revert") and seq == ["a", "b", "c"]


# ── _g_plan ──────────────────────────────────────────────────────────────────

@pytest.fixture
def gp(monkeypatch, rpc):
    class _L:
        address = LANE
    monkeypatch.setattr(v2, "_lane", lambda: _L())
    monkeypatch.setattr(v2, "_agg_of", lambda a: "0xagg")
    monkeypatch.setattr(v6, "_build_plans", lambda *a, **k: [_plan()])
    monkeypatch.setattr(v2, "g_tip_and_move", lambda p, eth, bw: (50.0, 0.02, 400.0))
    monkeypatch.setattr(v6, "safe_pool_preds", lambda *a: [{"type": "storage"}])
    monkeypatch.setattr(v6, "_base_wei", lambda: 5_000_000)
    monkeypatch.setattr(v2, "_rpc", lambda m, p: hex((10 << 128) | 777))
    monkeypatch.setattr(v6, "_pool_meta", lambda a: {"venue": "pancake" if "pancake" in a else "uniswap"})
    monkeypatch.setattr(config, "VT2G_GAS_EST", True, raising=False)
    monkeypatch.setattr(config, "VT2G_AVOID_VENUES", "pancake", raising=False)
    v2._est_neg.clear()
    w = {"asset": "cbETH", "record": _rec(), "borrower": BOR, "price": 3000.0}
    yield w
    v2._est_neg.clear()


def test_plan_uses_estimated_gas(gp):
    o = v2._g_plan(500.0, 0.995, -1, gp, 3000.0)
    assert o["gas"] == int(1_806_968 * 1.2) and "est 1806k" in o["desc"]


def test_plan_without_confirmation_skips_and_pauses_target(gp, rpc):
    rpc["sim"] = (_sim([]), None)
    assert v2._g_plan(500.0, 0.995, -1, gp, 3000.0) is None
    n = len(rpc["calls"])
    rpc["sim"] = (_sim([_liq()]), None)
    assert v2._g_plan(500.0, 0.995, -1, gp, 3000.0) is None       # пауза VT2G_GAS_EST_NEG_TTL — узлы не долбим
    assert len(rpc["calls"]) == n


def test_formula_mode_avoids_pancake(gp, rpc, monkeypatch):
    monkeypatch.setattr(config, "VT2G_GAS_EST", False, raising=False)
    assert v2._g_plan(500.0, 0.995, -1, gp, 3000.0) is None
    p = _plan()
    p["route_hops"] = [[("0xuni", "0xt")]]
    monkeypatch.setattr(v6, "_build_plans", lambda *a, **k: [p])
    o = v2._g_plan(500.0, 0.995, -1, gp, 3000.0)
    assert o["gas"] == p["gas"] and rpc["calls"] == []


def test_g_plan_uses_oracle_price_of_warm_state(monkeypatch):
    """VSP (20.11): ratio x считается от HF прогрева — план и заглушка оракула обязаны брать цену ТОГО ЖЕ чтения
    (state["oracle_price"]), а не rec вотчлиста (в обвале отстаёт вверх → BatchSkipped у живых целей)."""
    seen = []
    monkeypatch.setattr(v2, "_agg_of", lambda a: "0xagg")
    monkeypatch.setattr(v6, "_build_plans", lambda asset, src, by_m, syms, ratio, top, left=False:
                        seen.append(by_m[MID][0][1]["oracle_price"]) or [])
    v2._est_neg.pop(BOR, None)
    w = {"asset": "cbETH", "record": _rec(), "borrower": BOR, "price": 3000.0,
         "state": {"hf": 1.004, "oracle_price": 2900 * 10 ** 24}}
    assert v2._g_plan(1000.0, 0.99, -1, w, 3000.0) is None
    assert seen == [2900 * 10 ** 24]
    w["state"] = {"hf": 1.004}                     # нет цены в состоянии — как было
    v2._g_plan(1000.0, 0.99, -1, w, 3000.0)
    assert seen[-1] == 3000 * 10 ** 24


def test_route_race_override_for_vt2g(monkeypatch):
    """VRP (20.11): ноги маршрута VT2G — под её долю ставки и потолок, вне сборки — общие V6."""
    monkeypatch.setattr(config, "V6_ROUTE_RACE", True, raising=False)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MAX_GWEI", 1000.0, raising=False)
    base = v6.route_race_gwei(1000.0, 300_000, 1600.0)
    assert base == pytest.approx(min(1000.0, 0.35 * 1000 / 1600 * 1e18 / 300_000 / 1e9))
    v6._race_tl.pct, v6._race_tl.cap = 0.6, 3000.0
    try:
        assert v6.route_race_gwei(1000.0, 300_000, 1600.0) == pytest.approx(0.6 * 1000 / 1600 * 1e18 / 300_000 / 1e9)
    finally:
        v6._race_tl.pct = v6._race_tl.cap = None
    assert v6.route_race_gwei(1000.0, 300_000, 1600.0) == base
