"""BL (29.10): ставка гонки — с запасом баланса под L1-комиссию и с потолком цены проигрыша.

01:49/02:06 cbADA ($233/$107): tip = баланс // gasLimit − base → gasLimit × maxFee = весь баланс,
узел OP Stack добавил L1-комиссию → insufficient funds на всех узлах.
"""

from __future__ import annotations

import config
from cache.price_cache import update_price
from workers import svr_shot

BASE = int(0.015e9)                      # baseFee × headroom внутри maxFee (как ночью)


def _fees(tip):
    return {"maxFeePerGas": BASE + tip, "maxPriorityFeePerGas": tip}


def _set(monkeypatch, skip_pct=0.0):
    update_price("WETH", 2304.0)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "GAS_BALANCE_RESERVE_PCT", 0.95, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_LOSS_MAX_PCT", skip_pct, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_GAS", 90_000, raising=False)


def test_night_shot_leaves_room_for_l1_fee(monkeypatch):
    _set(monkeypatch)
    bal, gas_limit = 8_905_004_878_613_823, 1_116_700          # 0x3F41272b, 0x36ca2Fba 01:49
    out = svr_shot._race_tip_floor(_fees(int(0.5e9)), 232.96, 1_116_700, gas_limit, bal, None)
    assert gas_limit * out["maxFeePerGas"] <= int(bal * 0.95)
    # было 7.9594 gwei (100% баланса) → ≈7.56
    assert 7.5 < out["maxPriorityFeePerGas"] / 1e9 < 7.6


def test_floor_path_respects_reserve(monkeypatch):
    _set(monkeypatch)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", 0.0, raising=False)
    monkeypatch.setattr(config, "SVR_UNLOCK_TIP_MIN_GWEI", 1.5, raising=False)
    gas_limit = 600_000
    bal = gas_limit * (BASE + int(1.5e9))                       # ровно 100% под пол — теперь не влезает
    fees = _fees(int(0.5e9))
    assert svr_shot._race_tip_floor(fees, 100.0, 500_000, gas_limit, bal, None) == fees


def test_skip_loss_cap(monkeypatch):
    _set(monkeypatch, skip_pct=0.05)
    bal = int(0.0089e18)
    out = svr_shot._skip_loss_cap(_fees(int(7.96e9)), bal)
    cap = int(0.05 * bal / 90_000)                              # ≈4.94 gwei
    assert out["maxPriorityFeePerGas"] == cap
    assert out["maxFeePerGas"] == BASE + cap
    assert out["_capped_from"] == int(7.96e9)
    assert out["maxPriorityFeePerGas"] * 90_000 <= 0.05 * bal
    low = _fees(int(1.2e9))
    assert svr_shot._skip_loss_cap(low, bal) == low             # ниже потолка — не трогаем


def test_skip_loss_cap_off_and_unknown_balance(monkeypatch):
    _set(monkeypatch, skip_pct=0.0)
    hi = _fees(int(10e9))
    assert svr_shot._skip_loss_cap(hi, int(0.0089e18)) == hi
    monkeypatch.setattr(config, "SVR_SKIP_LOSS_MAX_PCT", 0.10, raising=False)
    assert svr_shot._skip_loss_cap(hi, 0) == hi                 # баланс неизвестен — fail-open
