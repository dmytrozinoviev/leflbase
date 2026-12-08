"""RRT + GL3 + SNAP (14.11.2026): газ на цель — главный ограничитель V6 вне Atlas.

Ночь 13→14.11 по цепи: победители вне Atlas — 1 флеш + 1–2 свопа UniV3 (0x4131C1b5: 15 целей 1.90M, 500 gwei),
наши взятые пачки V6 — 0.8–1.9M газа на 4–8 свопов, лимит в 2–3× больше расхода. Форк cbBTC 16195 (тот же V7 0xB94a2a58,
одна нога): 1 цель 333k (Uni 0.05%) / 453k (Aerodrome CL, выход $570 против $300), 4 цели 531–712k.
RRT — ноги по цене ставки гонки; GL3 — база роутера не идёт в лимит дважды; SNAP — 19.82 → 20.01 gwei (16222).
"""
import pytest

import config
from workers import v6_batch as v6
from core.adapters import morpho_v5_router as router


# ── SNAP ─────────────────────────────────────────────────────────────────────

def test_snap_lifts_just_below_round(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_TIP_SNAP_PCT", 0.05)
    monkeypatch.setattr(config, "V6_VT_TIP_SNAP_MIN_GWEI", 1.0)
    room = int(100e9)
    assert v6.snap_tip_wei(int(19.824e9), room) == int(20.01e9)        # 16222: проиграли 20.00 на 0.18 gwei
    assert v6.snap_tip_wei(int(13e9), room) == int(13e9)               # до 15 — 13% выше, не трогаем
    assert v6.snap_tip_wei(int(1.48e9), room) == int(1.51e9)           # шаг 0.5 до 5 gwei (боты: 1.50)
    assert v6.snap_tip_wei(int(499e9), int(600e9)) == int(500.01e9)    # 0x4131C1b5: 500.00
    assert v6.snap_tip_wei(int(19.824e9), int(19.9e9)) == int(19.824e9)   # потолок баланса не пускает
    assert v6.snap_tip_wei(int(0.8e9), room) == int(0.8e9)             # ниже порога — как есть


def test_snap_off(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_TIP_SNAP_PCT", 0.0)
    assert v6.snap_tip_wei(int(19.824e9), int(100e9)) == int(19.824e9)


def test_vt_tip_wei_snaps_within_balance(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_TIP_SNAP_PCT", 0.05)
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0)
    # хочу 19.82, баланс держит до ≈ 90 gwei на 2M газа
    assert v6.vt_tip_wei(19.824, 0.1, 5_000_000, 2_000_000, int(0.2e18), 0.9) == int(20.01e9)


# ── GL3 ──────────────────────────────────────────────────────────────────────

def test_legs_gas_without_router_base(monkeypatch):
    from core.adapters.v5_pools import V5_GAS_BASE
    monkeypatch.setattr(config, "V6_LEGS_NO_ROUTER_BASE", True)
    assert v6.legs_gas_of({"gas": V5_GAS_BASE + 110_000}) == 110_000
    assert v6.legs_gas_of({"gas": 50_000}) == 0
    monkeypatch.setattr(config, "V6_LEGS_NO_ROUTER_BASE", False)
    assert v6.legs_gas_of({"gas": V5_GAS_BASE + 110_000}) == V5_GAS_BASE + 110_000


def test_plan_gas_one_uni_leg_close_to_fork(monkeypatch):
    """1 цель, 1 нога Uni (роутер: 200k база + 20k нога + 90k хоп): было 851k лимита при 333k на форке."""
    monkeypatch.setattr(config, "V6_GAS_BASE", 500_000)
    monkeypatch.setattr(config, "V6_GAS_PER_ITEM", 60_000)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.8)
    monkeypatch.setattr(config, "V6_GAS_LEGS_MULT", 1.3)
    monkeypatch.setattr(config, "V6_GAS_BASE_SINGLE", 0, raising=False)
    monkeypatch.setattr(config, "V6_LEGS_NO_ROUTER_BASE", False)
    old, _ = v6.plan_gas(1, v6.legs_gas_of({"gas": 310_000}))
    monkeypatch.setattr(config, "V6_LEGS_NO_ROUTER_BASE", True)
    new, _ = v6.plan_gas(1, v6.legs_gas_of({"gas": 310_000}))
    assert old == 851_000 and new == 591_000
    assert new > 333_000 * 1.5                                          # запас к факту форка (S1) остаётся


# ── RRT ──────────────────────────────────────────────────────────────────────

def test_route_race_gwei(monkeypatch):
    monkeypatch.setattr(config, "V6_ROUTE_RACE", True)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_PCT", 0.35)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MAX_GWEI", 1000.0)
    # $570 оценки на 453k газа (форк A1) при ETH $1900 → 0.35 × 570 / 1900 / 453k ≈ 232 gwei
    assert v6.route_race_gwei(570.0, 453_000, 1900.0) == pytest.approx(231.8, rel=1e-3)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MAX_GWEI", 100.0)
    assert v6.route_race_gwei(570.0, 453_000, 1900.0) == 100.0
    monkeypatch.setattr(config, "V6_ROUTE_RACE", False)
    assert v6.route_race_gwei(570.0, 453_000, 1900.0) == 0.0


USDC_RAW_PER_USD = 10 ** 6
REC = {"collateral_symbol": "cbBTC", "debt_symbol": "USDC", "loan_decimals": 6,
       "market_params": {"lltv_wad": int(0.86e18)}}
SEIZED = 24_932_994                       # 0x362ff740 в 16195 (сатоши cbBTC)
RPC = 16_068_483_923 / SEIZED             # USDC-raw за единицу залога (возврат Morpho)


def _split(legs: int, gas: int, out_usd: float, seized: int = SEIZED) -> dict:
    hop = [("0x" + "aa" * 20, "cbBTC", "USDC", "uniswap")]
    per = seized // legs
    return {"seized": seized, "out": out_usd * USDC_RAW_PER_USD, "gas": gas, "paths": 4,
            "legs": [{"amount": per, "hops": hop, "out": 0.0, "gas": 0} for _ in range(legs)]}


def _env(monkeypatch, base: dict, alt: dict):
    calls = []

    def fake_split(_c, _l, amt, _rpc, per_unit, *_a, **_k):
        calls.append(per_unit)
        return alt if per_unit > 0 else base

    monkeypatch.setattr(router, "plan_split", fake_split)
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, rec: int(usd * USDC_RAW_PER_USD))
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda sym: 1900.0 if sym == "WETH" else 1.0)
    monkeypatch.setattr(config, "token_address", lambda sym: "0x" + "cc" * 20)
    monkeypatch.setattr(config, "V6_ROUTE_RACE", True)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_PCT", 0.35)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MIN_GWEI", 2.0)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MAX_GWEI", 1000.0)
    monkeypatch.setattr(config, "V6_ROUTE_RACE_MIN_COVER", 0.98)
    monkeypatch.setattr(config, "V6_LEGS_NO_ROUTER_BASE", True)
    return calls


def test_race_route_picks_lean_plan(monkeypatch):
    """База: 4 ноги SlipStream, 1.2M газа, выход на $25 лучше; гонка ≈ сотни gwei → 1 нога 420k выгоднее."""
    need = SEIZED * RPC / USDC_RAW_PER_USD
    base = _split(4, 1_200_000, need + 595.0)
    alt = _split(1, 420_000, need + 570.0)
    calls = _env(monkeypatch, base, alt)
    legs, gas = v6._legs_for(REC, SEIZED, int(67_000e24))
    assert len(calls) == 2 and calls[1] > 0
    assert len(legs) == 1 and gas == 420_000 - 200_000
    assert legs.race["legs"] == (4, 1)


def test_race_route_keeps_base_when_alt_sells_less(monkeypatch):
    need = SEIZED * RPC / USDC_RAW_PER_USD
    base = _split(4, 1_200_000, need + 595.0)
    alt = _split(1, 420_000, need + 570.0, seized=int(SEIZED * 0.9))      # гонка урезала размер — не берём
    _env(monkeypatch, base, alt)
    legs, gas = v6._legs_for(REC, SEIZED, int(67_000e24))
    assert len(legs) == 4 and gas == 1_000_000 and legs.race is None


def test_race_route_off_single_router_call(monkeypatch):
    need = SEIZED * RPC / USDC_RAW_PER_USD
    calls = _env(monkeypatch, _split(4, 1_200_000, need + 595.0), _split(1, 420_000, need + 570.0))
    monkeypatch.setattr(config, "V6_ROUTE_RACE", False)
    legs, _gas = v6._legs_for(REC, SEIZED, int(67_000e24))
    assert len(calls) == 1 and len(legs) == 4


# ── RE ───────────────────────────────────────────────────────────────────────

def test_tip_prize_capped_by_route_edge(monkeypatch):
    monkeypatch.setattr(config, "V6_TIP_ON_ROUTE_EDGE", True)
    assert v6.tip_prize({"prize": 704.0, "route_edge_usd": 300.0}) == 300.0      # Uni 0.05% на форке
    assert v6.tip_prize({"prize": 704.0, "route_edge_usd": 900.0}) == 704.0      # приз — потолок
    assert v6.tip_prize({"prize": 704.0, "route_edge_usd": 600.0, "cap_frac": 0.5}) == 300.0
    assert v6.tip_prize({"prize": 704.0}) == 704.0                               # оценки нет — как было
    monkeypatch.setattr(config, "V6_TIP_ON_ROUTE_EDGE", False)
    assert v6.tip_prize({"prize": 704.0, "route_edge_usd": 300.0}) == 704.0


def test_route_edge_share_of_chain(monkeypatch):
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, rec: int(usd * USDC_RAW_PER_USD))
    legs = v6._Legs([1])
    legs.out, legs.need, legs.total, legs.amounts_meta = 10_600e6, 10_000e6, 200, [50]
    assert v6._route_edge_usd(legs, {}) == pytest.approx(150.0)                   # ¼ плана цепочки



def test_plan_gas_single_base_vsl2(monkeypatch):
    """VSL2 (20.11): база одиночки 360k — 1 нога Uni: 479k лимита при 333k на форке (запас ≥1.4×)."""
    for k, v in (("V6_GAS_BASE", 500_000), ("V6_GAS_PER_ITEM", 60_000), ("V6_GAS_LIMIT_SCALE", 0.8),
                 ("V6_GAS_LEGS_MULT", 1.3), ("V6_LEGS_NO_ROUTER_BASE", True), ("V6_GAS_BASE_SINGLE", 360_000)):
        monkeypatch.setattr(config, k, v, raising=False)
    g, f = v6.plan_gas(1, v6.legs_gas_of({"gas": 310_000}))
    assert g == int(0.8 * 420_000 + 1.3 * 110_000) and g > 333_000 * 1.4 and f == 420_000 + 110_000
    assert v6.plan_gas(2, 110_000)[1] == 500_000 + 120_000 + 110_000          # пачки — прежняя база


def test_router_max_legs_override(monkeypatch):
    """VSL2: потолок ног пути на время сборки (thread-local) — VTS2 не строит 4 ноги."""
    from core.adapters import morpho_v5_router as rt
    monkeypatch.setattr(config, "MORPHO_V5_MAX_LEGS", 4, raising=False)
    seen = []
    monkeypatch.setattr(rt, "_paths", lambda *a, **k: seen.append(getattr(rt._plan_tl, "max_legs", None)) or [])
    rt._plan_tl.max_legs = 2
    try:
        rt.plan_split("cbBTC", "EURC", 10, 1.0, 0.0, None, 0.0)
    finally:
        rt._plan_tl.max_legs = None
    assert seen == [2] and getattr(rt._plan_tl, "max_legs", None) is None
