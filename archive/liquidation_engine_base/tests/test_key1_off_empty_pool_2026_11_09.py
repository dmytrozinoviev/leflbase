"""K1OFF (09.11): KEY_1 0x1C137093 выключена через OP_POOL_EXCLUDE → пул Morpho пуст.

Решение владельца 09.11: играем только условными tx (V6 на KEY_4, MVT на KEY_2). KEY_1 не пополняется
(0.0002 ETH) — выстрел с неё уходит с tip ≈0.05 gwei и проигрывает (cbXRP 2398: мы #32, конкурент #2 11.9 gwei).
Флагами Moonwell её не закрыть: MOONWELL_PAID_UNLOCK гейтит и MVT (mw_vt.enabled).
Тест фиксирует: пустой пул = «нет полосы» во всех путях выстрела, без падений и без подмены кошелька.
"""

from __future__ import annotations

from types import SimpleNamespace

import config
from core.adapters.base import ProtocolAdapter

KEY1 = "0x1C1370931B3e893e13e03f3A50907db7c5024a64"
KEY2 = "0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B"
KEY3 = "0xEdbd00e52545161E682F92Bf1D0C81355F533C19"
KEY4 = "0x1cD78507094eD8F16221d82F3C039641f3BB9E9E"


class _A:
    def __init__(self, a):
        self.address = a


def _prod_adapter(monkeypatch):
    class _Ad:
        name = "morpho"
        pool_operators = ProtocolAdapter.pool_operators
        primary_account = None
    ad = _Ad()
    ad._operators = [_A(KEY1), _A(KEY2), _A(KEY3), _A(KEY4)]
    ad._primary_account = None
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", True)
    monkeypatch.setattr(config, "V6_LANE", KEY4)
    monkeypatch.setattr(config, "V6_VT_ENABLED", True)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", ())
    monkeypatch.setattr(config, "VT2_ENABLED", False)
    monkeypatch.setattr(config, "MW_VT_ENABLED", True)
    monkeypatch.setattr(config, "MW_VT_LANE", KEY2)
    monkeypatch.setattr(config, "OP_POOL_EXCLUDE", tuple(a.lower() for a in (KEY2, KEY3, KEY1)))
    return ad


def test_prod_env_pool_is_empty(monkeypatch):
    ad = _prod_adapter(monkeypatch)
    assert ad.pool_operators == []
    monkeypatch.setattr(config, "OP_POOL_EXCLUDE", tuple(a.lower() for a in (KEY2, KEY3)))
    assert [a.address for a in ad.pool_operators] == [KEY1]          # откат — KEY_1 снова в пуле


def test_sniper_lane_none_on_empty_pool(monkeypatch):
    import workers.sniper_loop as sl
    ad = _prod_adapter(monkeypatch)
    monkeypatch.setattr(sl._adapters, "get_adapter_for", lambda pos: ad)
    assert sl._pick_protocol_lane(SimpleNamespace(protocol="morpho"), 0) is None
    assert sl._pick_protocol_lane(SimpleNamespace(protocol="morpho"), 3) is None


def test_svr_shot_and_moonwell_lanes_empty(monkeypatch):
    from workers import moonwell_shot, svr_shot
    ad = _prod_adapter(monkeypatch)
    monkeypatch.setattr("core.adapters.registry.get_adapter", lambda _n: ad)
    assert svr_shot._lanes(ad) == []
    assert moonwell_shot._lanes() == []
    assert moonwell_shot._pick_lane([], 0, 500_000) == (None, 0)
