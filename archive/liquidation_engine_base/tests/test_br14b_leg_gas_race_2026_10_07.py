"""
BR14b (BR0 §5.14) — цена газа ноги в маршрутизаторе v5 по ставке гонки.

BR14a: наш фактический газ ≈ победители (×1.14), но у призов лидера 0x0d35bdf9 (1–2 обмена, 0.42–0.82M) наш план —
3–4 ноги / 7–8 хопов (×1.83). Корень — `_plan_v5` оценивает газ ноги по базовой цене Base (~0.01 gwei). Флаг
MORPHO_V5_LEG_GAS_RACE (off | shadow | on): второй план по чаевым, которые политика даст этому призу.
Фикстура — реальный блок каскада 51357174 (cbXRP, BR9c): 4 ноги при базовой цене, 1 нога при 100 gwei.
"""
import json
import os

import pytest

import config
from cache.price_cache import update_price
from core.adapters import morpho_v5_router as router
from services import v5_pool_state as ps

FX = os.path.join(os.path.dirname(__file__), "fixtures", "br9c_block_51357174_cbxrp.json")


@pytest.fixture(autouse=True)
def _no_tick_cross_gas(monkeypatch):
    """MP4: газ пересечения тиков проверяется в test_mp4_*; здесь — логика ног по точному газу хопов."""
    monkeypatch.setattr(router, "V5_GAS_PER_TICK_CROSS", 0)


def _fx():
    fx = json.load(open(FX))
    tk = {p: {"tk": v["tk"], "net": {int(k): x for k, x in v["net"].items()},
              "lo": v["lo"], "hi": v["hi"], "center": v["center"]} for p, v in fx["ticks"].items()}
    gs = lambda p, now: dict(fx["states"][p.lower()], ts=0.0) if p.lower() in fx["states"] else None  # noqa: E731
    gt = lambda p, now: tk.get(p.lower())  # noqa: E731
    return fx, gs, gt


def _per_unit(gwei: float, eth: float = 4500.0) -> float:
    return gwei * 1e9 * eth / 1e18 * 1e6                 # loan-raw USDC за единицу газа


# ── 1. роутер ────────────────────────────────────────────────────────────────

def test_leg_gas_price_trims_legs_on_real_block():
    fx, gs, gt = _fx()
    seized = sum(l["amount"] for l in fx["legs"])
    rpc = fx["repaid"] / seized
    cheap = router.plan_split("cbXRP", "USDC", 2 * seized, rpc, _per_unit(0.01), gs, 0.0, gt)
    race = router.plan_split("cbXRP", "USDC", 2 * seized, rpc, _per_unit(100.0), gs, 0.0, gt)
    assert len(cheap["legs"]) == 4 and cheap["gas"] == 1_240_000
    assert len(race["legs"]) == 1 and race["gas"] < cheap["gas"] / 3
    # по цене гонки план с одной ногой выгоднее: выход − repaid − газ×100 gwei
    net = lambda a: a["out"] - a["seized"] * rpc - a["gas"] * _per_unit(100.0)  # noqa: E731
    assert net(race) > net(cheap)


def test_leg_gas_summary_counts_and_resets(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "shadow", raising=False)
    router.leg_gas_summary()
    router.note_leg_gas(1_240_000, 310_000, 100.0, 60.0, 120.0, False)
    router.note_leg_gas(620_000, 620_000, 50.0, 50.0, 2.0, False)
    s = router.leg_gas_summary()
    assert "mode=shadow plans=2 fewer_gas=1 applied=0" in s
    assert "race_gwei p50=120.00" in s and "max=120.0" in s
    assert "plans=0" in router.leg_gas_summary()


# ── 2. адаптер ───────────────────────────────────────────────────────────────

@pytest.fixture
def ad(monkeypatch):
    fx, _gs, _gt = _fx()
    for p, st in fx["states"].items():
        ps.set_state(p, dict(st, ts=9e18))
    for p, t in fx["ticks"].items():
        ps.set_ticks(p, {"tk": t["tk"], "net": {int(k): x for k, x in t["net"].items()},
                         "lo": t["lo"], "hi": t["hi"], "center": t["center"], "ts": 9e18})
    monkeypatch.setattr(config, "MORPHO_V5_TICK_MODEL", "on", raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", "0x" + "c5" * 20, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_TIP_MAX_GWEI", 0.0, raising=False)
    update_price("cbXRP", 3.0)
    update_price("WETH", 4500.0)
    from core.adapters.morpho_adapter import MorphoAdapter
    a = MorphoAdapter(contract_address="0x" + "c5" * 20)
    seized = sum(l["amount"] for l in fx["legs"])
    a._rec = {"market_params": {"loanToken": config.USDC_ADDRESS, "collateralToken": "0x" + "cb" * 20,
                                "oracle": "0x" + "aa" * 20, "irm": "0x" + "bb" * 20, "lltv_wad": 625 * 10 ** 15},
              "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "loan_decimals": 6,
              "oracle_price": int(fx["repaid"] / seized * 1.127 * 1e36),
              "collateral_raw": 2 * seized, "borrow_raw": 10 ** 15}
    router.leg_gas_summary()
    yield a
    ps.clear()


def test_flag_off_is_as_before_and_policy_not_consulted(ad, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "off", raising=False)
    monkeypatch.setattr(type(ad), "_race_leg_gwei", staticmethod(lambda *a: pytest.fail("off: no 2nd pass")))
    p = ad.plan_liquidation(ad._rec)
    assert p["leg_gas"] is None and len(p["legs"]) == 4
    assert "plans=0" in router.leg_gas_summary()


def test_shadow_keeps_plan_and_records_alternative(ad, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "off", raising=False)
    off = ad.plan_liquidation(ad._rec)
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "shadow", raising=False)
    monkeypatch.setattr(type(ad), "_race_leg_gwei", staticmethod(lambda *a: 100.0))
    p = ad.plan_liquidation(ad._rec)
    assert p["legs"] == off["legs"] and p["gas_estimate"] == off["gas_estimate"]
    assert p["leg_gas"] == {"mode": "shadow", "race_gwei": 100.0, "applied": False, "gas_base": 1_240_000,
                            "gas_race": 310_000, "legs_base": 4, "legs_race": 1}
    assert "plans=1 fewer_gas=1 applied=0" in router.leg_gas_summary()


def test_on_uses_race_plan(ad, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "on", raising=False)
    monkeypatch.setattr(type(ad), "_race_leg_gwei", staticmethod(lambda *a: 100.0))
    p = ad.plan_liquidation(ad._rec)
    assert len(p["legs"]) == 1 and p["gas_estimate"] == 310_000 and p["leg_gas"]["applied"] is True
    assert ad.estimate_net_profit_usd(ad._rec, p) > 0
    assert "applied=1" in router.leg_gas_summary()


def test_on_small_prize_policy_tip_changes_nothing(ad, monkeypatch):
    """Приз блока ~$70: политика даёт ~2 gwei — по этой цене 4 ноги так же выгодны, план прежний."""
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "off", raising=False)
    off = ad.plan_liquidation(ad._rec)
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_RACE", "on", raising=False)
    p = ad.plan_liquidation(ad._rec)
    assert 0.5 < p["leg_gas"]["race_gwei"] < 10
    assert p["legs"] == off["legs"]


def test_race_gwei_follows_policy_and_cap(ad, monkeypatch):
    from cache.gas_cache import get_fire_tip_wei
    split = {"out": 1_100_000_000.0, "seized": 1_000, "gas": 1_000_000}      # оценка $1 100 − $100 = $1 000
    base = {"loan_price": 1.0, "coll_sym": "cbXRP"}
    g = ad._race_leg_gwei(split, 100_000.0, base, 10 ** 6)
    mult = config.MORPHO_V5_GAS_LIMIT_MULT
    assert g == pytest.approx(get_fire_tip_wei(1000.0, int(1_000_000 * mult), config.GAS_MULTIPLIER_ATTACK,
                                               race=True, expected_gas=1_000_000) / 1e9)
    assert g > 10                                                     # $1 000 × 15% / 4500 / 1M газа ≈ 33 gwei
    monkeypatch.setattr(config, "MORPHO_V5_LEG_GAS_TIP_MAX_GWEI", 4.0, raising=False)
    assert ad._race_leg_gwei(split, 100_000.0, base, 10 ** 6) == 4.0
    assert ad._race_leg_gwei({"out": 1.0, "seized": 1_000, "gas": 1}, 100_000.0, base, 10 ** 6) == 0.0
