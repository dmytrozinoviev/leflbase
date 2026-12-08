"""RT (25.10): ставка гонки = доля оценки на ожидаемый газ, сколько держит баланс (AERO 0xcEEA5c19 11:29)."""

from __future__ import annotations

import config
from cache.price_cache import update_price
from workers import svr_shot


def _set(monkeypatch, pct=0.35):
    update_price("WETH", 2660.0)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", pct, raising=False)


BASE = int(0.01e9)                       # запас baseFee внутри maxFee


def _fees(tip):
    return {"maxFeePerGas": BASE + tip, "maxPriorityFeePerGas": tip}


def test_pct_of_est_when_balance_allows(monkeypatch):
    _set(monkeypatch)
    # $30 × 35% = $10.5 на 420k газа при $2660 → ≈9.40 gwei; баланс 0.01 ETH держит
    out = svr_shot._race_tip_floor(_fees(int(0.64e9)), 30.0, 420_000, 546_000, 10 ** 16, None)
    assert abs(out["maxPriorityFeePerGas"] / 1e9 - 9.398) < 0.01
    assert out["maxFeePerGas"] == BASE + out["maxPriorityFeePerGas"]


def test_balance_caps_instead_of_giving_up(monkeypatch):
    _set(monkeypatch)
    # BL (29.10): под ставку — 95% баланса (запас под L1-комиссию OP Stack), не 100%.
    # 0.0012 ETH × 0.95 / 546k ≈ 2.088 gwei maxFee → tip = 2.088 − base
    out = svr_shot._race_tip_floor(_fees(int(0.64e9)), 30.0, 420_000, 546_000, int(0.0012e18), None)
    assert out["maxFeePerGas"] * 546_000 <= int(0.0012e18 * 0.95)
    assert abs(out["maxPriorityFeePerGas"] / 1e9 - (int(0.0012e18 * 0.95) // 546_000 - BASE) / 1e9) < 1e-6
    # 4 ноги, лимит 1.781M — как в 11:29: 95% баланса держит ≈0.63 gwei < 0.64 → ставка не растёт
    out = svr_shot._race_tip_floor(_fees(int(0.64e9)), 30.15, 1_370_000, 1_781_000, int(0.0012e18), None)
    assert out["maxPriorityFeePerGas"] == int(0.64e9)


def test_joint_cap_and_never_lower(monkeypatch):
    _set(monkeypatch)
    out = svr_shot._race_tip_floor(_fees(int(0.5e9)), 30.0, 420_000, 546_000, 10 ** 16, int(3e9))
    assert out["maxPriorityFeePerGas"] == int(3e9)
    hi = _fees(int(20e9))
    assert svr_shot._race_tip_floor(hi, 30.0, 420_000, 546_000, 10 ** 17, None) == hi
    assert svr_shot._race_tip_floor(_fees(int(0.5e9)), 0.0, 420_000, 546_000, 10 ** 17, None)["maxPriorityFeePerGas"] == int(0.5e9)
