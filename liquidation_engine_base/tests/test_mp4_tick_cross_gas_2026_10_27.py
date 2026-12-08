"""MP4 (27.10): газ плана v5 учитывает пересечённые инициализированные тики (модель тиков роутера).

Реплей пролива 24.10 (scripts/pe_callsim.py --any): cbETH/USDC 0xD4BDD2aF, долг $30.8k, 4 ноги — исполнение v5
1.67M газа против модели «хоп = константа» 1.30M; лимит 1.3× = 1.69M < 1.67M + 21k + calldata → out-of-gas
у приза $2,281. Остальные 54 случая пролива — в пределах модели."""
from types import SimpleNamespace

import pytest

from core.adapters import morpho_v5_router as router
from tests.test_br9c_tick_model_2026_10_05 import _fx, _getters


def _pool(tk, tc0, tc):
    return SimpleNamespace(tk=tk, tc=tc), tc0


def test_ticks_crossed_counts_initialized_ticks_between_start_and_end():
    p1, s1 = _pool([-30, -20, -10, 0, 10], 5, -25)       # вниз: 0, −10, −20 — три тика
    p2, s2 = _pool([100, 200, 300], 150, 320)            # вверх: 200, 300
    p3, s3 = _pool([1, 2], 1, 1)                          # не двигался
    paths = [[(p1, "a", "b"), (p2, "b", "c")], [(p1, "a", "b"), (p3, "b", "c")]]   # p1 общий — один раз
    tc0 = {id(p1): s1, id(p2): s2, id(p3): s3}
    assert router._ticks_crossed(paths, tc0) == 5


def test_no_tick_model_counts_zero():
    p = SimpleNamespace(tk=None, tc=0)
    assert router._ticks_crossed([[(p, "a", "b")]], {}) == 0


def test_plan_gas_adds_crossings(monkeypatch):
    fx, tk, legs = _fx()
    gs, gt = _getters(fx, tk)
    seized = sum(l["amount"] for l in legs)
    rpc = fx["repaid"] / seized
    monkeypatch.setattr(router, "V5_GAS_PER_TICK_CROSS", 0)
    base = router.plan_split("cbXRP", "USDC", 4 * seized, rpc, 0.0, gs, 0.0, gt)
    monkeypatch.setattr(router, "V5_GAS_PER_TICK_CROSS", 10_000)
    plan = router.plan_split("cbXRP", "USDC", 4 * seized, rpc, 0.0, gs, 0.0, gt)
    assert plan["ticks_crossed"] == base["ticks_crossed"] > 0
    assert plan["gas"] == base["gas"] + 10_000 * plan["ticks_crossed"]
    cp = router.plan_split("cbXRP", "USDC", 4 * seized, rpc, 0.0, gs, 0.0)    # без тиков — как было
    assert cp["ticks_crossed"] == 0


@pytest.mark.parametrize("n", [0])
def test_default_constant_is_set(n):
    from core.adapters.v5_pools import V5_GAS_PER_TICK_CROSS
    assert V5_GAS_PER_TICK_CROSS > n
