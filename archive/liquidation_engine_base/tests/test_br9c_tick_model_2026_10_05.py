"""
BR9c (BR0 §5.9a п. 5) — модель свопа v5 по тикам вместо одной L активного диапазона.

Реплей BR9a: 16 ProfitTooLow в блоке 51357175 (каскад cbXRP 15.09) — CP на одной L обещал
1.016–1.034× нужного, факт 0.68–0.996×. Корень на призе 0x4491e562: нога через SlipStream
0xA6da… (шаг тиков 2000) — за тиком −198000 ликвидности нет вовсе, а CP считал L бесконечной.

1. Реальный блок (фикстура: состояние + тики 6 пулов плана на 51357174, Infura archive):
   тиковая модель воспроизводит факт до 1e-5, CP — нет; налив с тиками не обещает мёртвую ногу.
2. Синтетика: без пересечения = CP; пересечение тика вниз/вверх — ручной счёт; разрыв L=0;
   край окна → 0 (fail-closed), partial → выход до края.
3. read_ticks: биты tickBitmap → тики; упавший ticks() снимает пул; края окна — наружу.
4. Адаптер: off — тики не трогаются (как было); on — сайзинг по тикам, без тиков нет маршрута;
   shadow/on — сравнение моделей в [V5_TICK].
"""
import json
import math
import os

import pytest

import config
from core.adapters import morpho_v5_router as router
from core.adapters.v5_pools import V5_POOLS
from services import v5_pool_state as ps

FX = os.path.join(os.path.dirname(__file__), "fixtures", "br9c_block_51357174_cbxrp.json")
META = {m["pool"].lower(): m for m in V5_POOLS}
P_XW = "0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6"    # WETH/cbXRP SlipStream-3 (t0 WETH)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ps.clear()
    ps._spacing.clear()
    ps.tick_summary()                      # обнулить счётчики тени
    monkeypatch.setattr(config, "MORPHO_V5_TICK_MODEL", "off", raising=False)
    yield
    ps.clear()


def _fx():
    fx = json.load(open(FX))
    tk = {p: {"tk": v["tk"], "net": {int(k): x for k, x in v["net"].items()},
              "lo": v["lo"], "hi": v["hi"], "center": v["center"]} for p, v in fx["ticks"].items()}
    legs = [{"amount": l["amount"], "hops": [tuple(h) for h in l["hops"]]} for l in fx["legs"]]
    return fx, tk, legs


def _getters(fx, tk):
    return (lambda p, now: dict(fx["states"][p.lower()], ts=0.0) if p.lower() in fx["states"] else None,
            lambda p, now: tk.get(p.lower()))


# ── 1. реальный блок ─────────────────────────────────────────────────────────

def test_real_block_tick_model_reproduces_the_revert():
    fx, tk, legs = _fx()
    gs, gt = _getters(fx, tk)
    cp = router.reprice_legs(legs, gs, 0.0) / fx["need"]
    tick_part = router.reprice_legs(legs, gs, 0.0, gt, partial=True) / fx["need"]
    assert cp > 1.0                                        # CP: «прибыльно» — это и подписал движок
    assert abs(tick_part - fx["got_vs_need"]) < 1e-5       # факт eth_call: 0.784107
    assert router.reprice_legs(legs, gs, 0.0, gt) == 0.0   # сайзинг: нога за краем ликвидности не продаётся


def test_real_block_split_with_ticks_does_not_revert_and_cp_split_does():
    fx, tk, legs = _fx()
    gs, gt = _getters(fx, tk)
    seized = sum(l["amount"] for l in legs)
    rpc = fx["repaid"] / seized
    coll = 4 * seized                                      # залога больше, чем берёт план (частичная)
    cp_plan = router.plan_split("cbXRP", "USDC", coll, rpc, 0.0, gs, 0.0)
    tk_plan = router.plan_split("cbXRP", "USDC", coll, rpc, 0.0, gs, 0.0, gt)
    for plan in (cp_plan, tk_plan):
        assert plan["seized"] > 0
    cp_real = router.reprice_legs(cp_plan["legs"], gs, 0.0, gt, partial=True)
    tk_real = router.reprice_legs(tk_plan["legs"], gs, 0.0, gt, partial=True)
    assert cp_real < cp_plan["seized"] * rpc               # CP-план ревертнул бы (ProfitTooLow)
    assert tk_real >= tk_plan["seized"] * rpc              # тиковый — окупает repaid
    assert abs(tk_real / tk_plan["out"] - 1.0) < 1e-3      # и обещает то, что исполнится
    dead = "0xa6da283cf7d06b2279626e787c329d6acf7e2994"
    used = {h[0].lower() for l in tk_plan["legs"] for h in l["hops"]}
    assert dead not in used or tk_real >= tk_plan["seized"] * rpc


# ── 2. синтетика ─────────────────────────────────────────────────────────────

def _pool(L, tick, ticks, net, lo=-10_000, hi=10_000, fee=0):
    st = {"L": L, "sqrtP": int(math.exp(tick * router._HALF_LN_TICK) * 2 ** 96), "tick": tick,
          "fee": fee, "bal0": 10 ** 40, "bal1": 10 ** 40}
    tk = {"tk": sorted(ticks), "net": net, "lo": lo, "hi": hi}
    return router._Pool(META[P_XW.lower()], st), router._Pool(META[P_XW.lower()], st, tk)


def test_no_crossing_equals_constant_product():
    cp, tp = _pool(10 ** 18, 5, [-5000, 5000], {-5000: 10 ** 17, 5000: -10 ** 17})
    for tin in ("WETH", "cbXRP"):
        a, _ = cp.quote(tin, 10 ** 14)
        b, _ = tp.quote(tin, 10 ** 14)
        assert abs(a / b - 1.0) < 1e-9


def test_crossing_down_switches_to_lower_liquidity():
    """Продаём token0 (√P падает): до тика −100 L=1e18, ниже — 1e17 (на тике net=+9e17 → L−net)."""
    L1, L2 = 1e18, 1e17
    cp, tp = _pool(int(L1), 0, [-100], {-100: int(L1 - L2)})
    sp0, sp_t = cp.sp, math.exp(-100 * router._HALF_LN_TICK)
    to_tick = L1 * (1 / sp_t - 1 / sp0)                   # вход до тика
    amt = 2 * to_tick
    sp2 = L2 / (L2 / sp_t + (amt - to_tick))
    want = L1 * (sp0 - sp_t) + L2 * (sp_t - sp2)
    got, st = tp.step("WETH", amt)
    assert abs(got / want - 1.0) < 1e-9 and st[1] == pytest.approx(L2) and st[2] == -101
    assert cp.quote("WETH", amt)[0] > got * 1.01            # CP переоценивает


def test_crossing_up_and_liquidity_gap():
    """Продаём token1 (√P растёт): на тике 50 ликвидность уходит в 0 до тика 150, там возвращается."""
    L1 = 1e18
    _cp, tp = _pool(int(L1), 0, [50, 150], {50: -int(L1), 150: int(L1)})
    sp0 = tp.sp
    s50, s150 = (math.exp(t * router._HALF_LN_TICK) for t in (50, 150))
    to50 = L1 * (s50 - sp0)
    amt = to50 + 0.5 * L1 * (s150 * 1.001 - s150)
    sp2 = s150 + (amt - to50) / L1
    want = L1 * (1 / sp0 - 1 / s50) + L1 * (1 / s150 - 1 / sp2)
    got, st = tp.step("cbXRP", amt)
    assert abs(got / want - 1.0) < 1e-9 and st[2] == 150


def test_window_edge_is_fail_closed_and_partial_returns_up_to_edge():
    L1 = 1e18
    _cp, tp = _pool(int(L1), 0, [], {}, lo=-20, hi=20)
    s20 = math.exp(20 * router._HALF_LN_TICK)
    big = 10 * L1 * (s20 - tp.sp)
    assert tp.step("cbXRP", big)[0] == 0.0
    part, _ = tp.step("cbXRP", big, partial=True)
    assert part == pytest.approx(L1 * (1 / tp.sp - 1 / s20), rel=1e-9)


def test_fee_is_taken_from_input():
    _cp, tp0 = _pool(10 ** 18, 0, [], {}, fee=0)
    _cp, tp1 = _pool(10 ** 18, 0, [], {}, fee=3000)
    a = 10 ** 14
    assert tp1.step("WETH", a)[0] == pytest.approx(tp0.step("WETH", a * 0.997)[0], rel=1e-12)


# ── 3. read_ticks ────────────────────────────────────────────────────────────

def _word(*bits):
    return sum(1 << b for b in bits).to_bytes(32, "big")


def test_read_ticks_parses_bitmap_and_drops_pool_on_failed_tick(monkeypatch):
    from eth_abi import decode, encode
    monkeypatch.setattr(config, "MORPHO_V5_TICK_WINDOW", 0.06, raising=False)
    a, b = V5_POOLS[0]["pool"].lower(), V5_POOLS[1]["pool"].lower()
    states = {a: {"tick": 1000}, b: {"tick": 1000}}
    spacing = {a: 60, b: 60}

    def agg(calls):
        out = []
        for target, _f, data in calls:
            p, sel = target.lower(), bytes(data[:4])
            if sel == ps._SEL_SPACING:
                out.append((True, encode(["int24"], [spacing[p]])))
            elif sel == ps._SEL_BITMAP:
                w = decode(["int16"], bytes(data[4:]))[0]
                # компрессированные 10 и 20 → тики 600 и 1200; 255 → 15300 — вне окна ±6%
                out.append((True, _word(10, 20, 255) if w == 0 else _word()))
            else:
                t = decode(["int24"], bytes(data[4:]))[0]
                if p == b and t == 1200:
                    out.append((False, b""))
                else:
                    out.append((True, encode(["uint128", "int128"], [5, -t])))
        return out

    got = ps.read_ticks(agg, states, 7.0, [a, b])
    assert b not in got                                   # упал ticks() — пула нет
    assert got[a]["tk"] == [600, 1200] and got[a]["net"][600] == -600
    R = ps._window_ticks()
    assert got[a]["lo"] <= 1000 - R - 60 and got[a]["hi"] >= 1000 + R + 60   # края наружу
    assert got[a]["center"] == 1000 and got[a]["ts"] == 7.0
    assert ps._spacing[a] == 60


def test_parse_results_reads_tick_from_slot0():
    from eth_abi import encode
    res = []
    for _p in V5_POOLS:
        res += [(True, encode(["uint160", "int24"], [2 ** 96, -12345])),
                (True, (7).to_bytes(32, "big")), (True, (500).to_bytes(32, "big")),
                (True, (1).to_bytes(32, "big")), (True, (1).to_bytes(32, "big"))]
    got = ps.parse_results(res, 1.0)
    assert got[V5_POOLS[0]["pool"].lower()]["tick"] == -12345


def test_stale_pools_by_center_drift(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_TICK_WINDOW", 0.06, raising=False)
    a, b = V5_POOLS[0]["pool"], V5_POOLS[1]["pool"]
    half = ps._window_ticks() // 2
    for p, t in ((a, 0), (b, half + 5)):
        ps.set_state(p, {"L": 1, "sqrtP": 2 ** 96, "tick": t, "fee": 0, "bal0": 1, "bal1": 1, "ts": 0.0})
        ps.set_ticks(p, {"tk": [], "net": {}, "lo": -1, "hi": 1, "center": 0, "ts": 0.0})
    stale = ps.ticks_stale_pools(0.0)
    assert b.lower() in stale and a.lower() not in stale


def test_tick_mode_aliases(monkeypatch):
    for raw, want in (("1", "on"), ("true", "on"), ("0", "off"), ("", "off"), ("shadow", "shadow")):
        monkeypatch.setattr(config, "MORPHO_V5_TICK_MODEL", raw, raising=False)
        assert ps.tick_mode() == want


# ── 4. адаптер ───────────────────────────────────────────────────────────────

def _adapter_on_fixture(monkeypatch, mode):
    from cache.gas_cache import update_gas_price
    from cache.price_cache import update_price
    from core.adapters.morpho_adapter import MorphoAdapter
    fx, tk, legs = _fx()
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", "0x" + "B5" * 20, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_TICK_MODEL", mode, raising=False)
    import time as _t
    now = _t.time()
    for p, st in fx["states"].items():
        ps.set_state(p, dict(st, ts=now))
    for p, t in tk.items():
        ps.set_ticks(p, dict(t, ts=now))
    update_price("WETH", 4500.0)
    update_price("cbXRP", 2.9)
    update_price("USDC", 1.0)
    update_gas_price(0.01)
    seized = sum(l["amount"] for l in legs)
    # oracle_price × (1/LIF) = repaid на единицу залога (как в плане события)
    lif_inv = 10 ** 18 * 1000 // 1127
    oracle = int(fx["repaid"] / seized * 10 ** 36 * 10 ** 18 / lif_inv)
    rec = {"market_params": {"loanToken": config.token_address("USDC"),
                             "collateralToken": config.token_address("cbXRP"),
                             "oracle": "0x" + "11" * 20, "irm": "0x" + "22" * 20, "lltv_wad": 625 * 10 ** 15},
           "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "loan_decimals": 6,
           "oracle_price": oracle, "collateral_raw": 4 * seized, "borrow_raw": 10 ** 15}
    return MorphoAdapter(contract_address="0x" + "B5" * 20), rec, fx, tk


def test_adapter_off_does_not_touch_ticks(monkeypatch):
    calls = []
    real = router.plan_split
    monkeypatch.setattr(router, "plan_split", lambda *a, **k: calls.append(a) or real(*a, **k))
    ad, rec, _fx_, _tk = _adapter_on_fixture(monkeypatch, "off")
    plan = ad.plan_liquidation(rec)
    assert plan["v5"] and calls and calls[0][-1] is None   # get_ticks не передан
    assert "plans=0" in ps.tick_summary()


def test_adapter_on_sizes_by_ticks_and_shadow_compares(monkeypatch):
    ad, rec, fx, tk = _adapter_on_fixture(monkeypatch, "on")
    gs, gt = _getters(fx, tk)
    plan = ad.plan_liquidation(rec)
    real = router.reprice_legs(plan["legs"], gs, 0.0, gt, partial=True)
    assert real >= plan["repaid"]                          # не ProfitTooLow
    s = ps.tick_summary()
    assert "mode=on" in s and "plans=1" in s and "tick_short=0" in s


def test_adapter_shadow_flags_the_cp_plan_as_short(monkeypatch):
    ad, rec, _fx_, _tk = _adapter_on_fixture(monkeypatch, "shadow")
    ad.plan_liquidation(rec)
    s = ps.tick_summary()
    assert "mode=shadow" in s and "plans=1" in s and "tick_short=1" in s


def test_adapter_on_without_ticks_has_no_route(monkeypatch):
    ad, rec, _fx_, _tk = _adapter_on_fixture(monkeypatch, "on")
    with ps._lock:
        ps._ticks.clear()
    with pytest.raises(ValueError):
        ad.plan_liquidation(rec)
