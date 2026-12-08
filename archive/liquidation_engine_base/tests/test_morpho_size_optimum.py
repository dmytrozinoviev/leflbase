"""Readiness №7 (fixplan 2026-08-14) — размер файра считается как оптимум прибыли.

`MORPHO_MAX_POOL_IMPACT_PCT = 0.5%` было выбрано как БЕЗОПАСНОЕ, а не как оптимальное, и
одна константа на всех рынках одновременно недобирала там, где бонус большой (lltv=0.86 →
4.38%), и перебирала там, где он тонкий (lltv=0.945 → 1.68%). Теперь размер = argmax
прибыли по модели impact'а, а константа осталась потолком на ошибку САМОЙ модели
(constant-product занижает impact на concentrated-liquidity пулах).

    P(x) = x·[(1−fee)·(1 − x/(D+x)) − 1/LIF],  D = TVL/2   →   x* = D·(√((1−fee)·LIF) − 1)
"""

from __future__ import annotations

import pytest

import config
from analysis.dex_liquidity_model import estimate_price_impact, optimal_trade_size_usd
from core.adapters.morpho_adapter import MorphoAdapter, inv_lif_wad

CONTRACT = "0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE"
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BORROWER = "0x1111111111111111111111111111111111111111"


def _profit(x: float, tvl: float, fee: float, cost: float) -> float:
    return x * ((1.0 - fee) * (1.0 - estimate_price_impact(x, tvl)) - cost)


# ── сама оптимизация ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lltv", [0.86, 0.915, 0.945, 0.98])
def test_optimum_really_is_the_maximum(lltv):
    """Численная проверка аналитики: соседние размеры дают МЕНЬШЕ прибыли."""
    tvl, fee = 10_000_000.0, 0.0005
    cost = inv_lif_wad(int(lltv * 1e18)) / 1e18
    x = optimal_trade_size_usd(tvl, fee, cost)
    assert x > 0
    best = _profit(x, tvl, fee, cost)
    for k in (0.5, 0.8, 0.95, 1.05, 1.2, 2.0):
        assert _profit(x * k, tvl, fee, cost) <= best + 1e-9


def test_thin_bonus_gets_a_smaller_slice_than_a_fat_one():
    """Смысл пункта: одна константа не может быть верной на обоих рынках сразу."""
    tvl, fee = 10_000_000.0, 0.0005
    fat = optimal_trade_size_usd(tvl, fee, inv_lif_wad(int(0.86e18)) / 1e18)
    thin = optimal_trade_size_usd(tvl, fee, inv_lif_wad(int(0.945e18)) / 1e18)
    assert fat > 2 * thin
    assert fat / tvl > 0.005 > thin / tvl      # 0.5% попадала МИМО обоих


def test_route_that_cannot_pay_for_itself_is_refused():
    """fee ≥ бонуса → прибыли нет ни при каком размере: 0, а не «немножко попробуем»."""
    assert optimal_trade_size_usd(10_000_000.0, 0.05,
                                  inv_lif_wad(int(0.945e18)) / 1e18) == 0.0
    assert optimal_trade_size_usd(0.0, 0.0005, 0.95) == 0.0


def test_safety_fraction_costs_little_profit():
    """Обоснование MORPHO_SIZE_OPTIMUM_FRACTION: максимум плоский — 75% размера отдают
    ≥90% модельной прибыли, покупая запас против занижения impact'а."""
    tvl, fee = 10_000_000.0, 0.0005
    cost = inv_lif_wad(int(0.86e18)) / 1e18
    x = optimal_trade_size_usd(tvl, fee, cost)
    frac = config.MORPHO_SIZE_OPTIMUM_FRACTION
    assert 0.9 < _profit(x * frac, tvl, fee, cost) / _profit(x, tvl, fee, cost) <= 1.0


# ── интеграция в сайзинг ─────────────────────────────────────────────────────────

def _record(lltv: float, collateral_raw: int) -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": "0x" + "0a" * 20, "irm": "0x" + "0b" * 20,
                          "lltv_wad": int(lltv * 1e18)},
        "oracle_price": 3 * 10 ** 27,          # WETH→USDC @ $3000
        "collateral_raw": 10_000 * 10 ** 18,   # заведомо больше любого маршрута
        "borrow_raw": 20_000_000 * 10 ** 6,
    }


def _sized_usd(lltv: float) -> float:
    plan = MorphoAdapter(contract_address=CONTRACT).plan_liquidation(_record(lltv, 0))
    assert plan["depth_capped"] is True
    return plan["seized_usd"]


def test_sizing_uses_the_optimum_not_the_ceiling():
    """Жирный бонус берёт БОЛЬШЕ прежних 0.5% TVL, тонкий — МЕНЬШЕ. Именно этого нельзя
    было получить одной константой."""
    fat, thin = _sized_usd(0.86), _sized_usd(0.945)
    assert fat > thin
    plan = MorphoAdapter(contract_address=CONTRACT).plan_liquidation(_record(0.945, 0))
    assert thin < 0.005 * plan["route_liquidity_usd"]


def test_ceiling_still_binds_as_a_model_error_backstop(monkeypatch):
    """Потолок не декоративен: опустив его, обязаны увидеть меньший размер."""
    before = _sized_usd(0.86)
    monkeypatch.setattr(config, "MORPHO_MAX_POOL_IMPACT_PCT", 0.001)
    after = _sized_usd(0.86)
    assert after < before
