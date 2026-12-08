"""VTG (06.11 tBTC 14234, блок 53935707): VT6 легла пустой за metacall с tip 5.74 при балансе 0.106 ETH — ставка
считалась долей приза на ЛИМИТ газа (одиночная 2.02M), хвост с 24.1 gwei стоял последним nonce за одиночными
4.2–5.7; 14235 ушёл на слабую полосу (0.0046 ETH, tip 2.0 при «хочу» 5.99)."""
import pytest

import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)


@pytest.fixture
def r14234(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2203.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10609e18))
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GWEI", 150.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 25.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_BALANCE_USE", 0.9, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 25_124.0
    st["vt_singles"] = [{"calldata": bytes([i]), "gas": 2_020_000, "pair": "tBTC", "prize": p}
                        for i, p in enumerate((73.0, 68.0, 64.0, 54.0), start=1)]
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_370_000, "pair": "tBTC", "prize": 362.0}]
    st["vt_prize"] = 621.0
    return st


def test_tip_from_expected_gas_not_limit(env, r14234):
    assert v6._vt_start(r14234) == "sent"
    tips = {tx["data"]: tx["maxPriorityFeePerGas"] / 1e9 for tx in _Acct.signed}
    # было 5.74 (лимит 2.02M); на ожидаемый расход 1.01M — ×2
    assert tips[bytes([1])] == pytest.approx(11.48, rel=1e-2)
    # лимит газа в tx — прежний (секвенсер проверяет баланс по нему)
    assert all(tx["gas"] in (2_020_000, 2_370_000) for tx in _Acct.signed)


def test_whole_chain_sorted_by_tip_tail_first(env, r14234):
    assert v6._vt_start(r14234) == "sent"
    tips = [tx["maxPriorityFeePerGas"] for tx in _Acct.signed]
    assert tips == sorted(tips, reverse=True)
    assert _Acct.signed[0]["data"] == b"\x09"                 # хвост $362 → потолок 25 gwei — голова цепочки
    assert tips[0] == pytest.approx(25e9, rel=1e-6)
    assert [tx["nonce"] for tx in _Acct.signed] == sorted(tx["nonce"] for tx in _Acct.signed)


def test_weak_lane_skips_round(env, monkeypatch):
    # 14235: KEY_3 0.0046 ETH, лимит одиночной 2.04M → баланс держит ≈2 gwei при «хочу» ≈6 → раунд не берём
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2203.0)
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GAS_FRAC", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_PCT", 0.35, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 1_097.0
    st["vt_singles"] = [{"calldata": b"\x01", "gas": 2_040_000, "pair": "tBTC", "prize": 77.0}]
    st["vt_plans"] = []
    st["vt_prize"] = 77.0
    assert v6._vt_start(st) == "skip"
    assert not _Acct.signed


def test_singles_own_gas_frac_beats_20_6(env, r14234, monkeypatch):
    # VTS: одиночные на 0.25 лимита, доля 0.5 приза: $68 → ≈30.6 gwei > 20.6 у 0x7e19; хвост остаётся на 0.5
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GAS_FRAC", 0.25, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_PCT", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 35.0, raising=False)
    assert v6._vt_start(r14234) == "sent"
    tips = {tx["data"]: tx["maxPriorityFeePerGas"] / 1e9 for tx in _Acct.signed}
    assert tips[bytes([2])] == pytest.approx(0.5 * 68 / 2203 * 1e18 / 505_000 / 1e9, rel=1e-2)
    assert min(tips[bytes([i])] for i in (2, 3, 4)) > 20.6
    assert tips[b"\x09"] == pytest.approx(35.0, rel=1e-6)          # хвост $362 → потолок 35
    t = [tx["maxPriorityFeePerGas"] for tx in _Acct.signed]
    assert t == sorted(t, reverse=True)
