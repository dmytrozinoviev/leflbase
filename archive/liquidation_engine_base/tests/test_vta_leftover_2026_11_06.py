"""VTA (06.11, cbXRP 2299 блок 53756489): условная пачка VT6 — только остатки Atlas; ставка от их суммы;
LB6 — явное исключение пустых полос из пула выстрелов."""
import pytest

import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _st, env  # noqa: F401  (фикстура)

# cbXRP 2299: призы позиций по событиям Liquidate (Atlas — idx 2, остальное — вне Atlas)
ATLAS = [16178.9, 1578.7, 1333.4, 983.5, 948.9, 405.7, 320.7, 77.8, 43.9, 28.6]
LEFT = [25.9, 18.2, 18.0, 16.1, 14.3, 8.4, 8.3, 7.3, 7.2, 5.4, 2.1, 1.2, 1.0, 0.4]


def _cands(prizes):
    return [(f"0x{i:040x}", {}, 0.99, 0.99, p) for i, p in enumerate(prizes)]


def test_leftover_selects_exactly_what_atlas_left():
    # $30 с запасом: берёт и самую мелкую цель Atlas ($28.6 — контракт отсеет), зато не теряет $25.9 (лучший остаток)
    left = v6.vt_leftover(_cands(ATLAS + LEFT), 30.0, 0)
    assert sorted(c[4] for c in left) == sorted(LEFT + [28.6])
    assert sum(c[4] for c in left) == pytest.approx(162.6, abs=0.5)
    left = v6.vt_leftover(_cands(ATLAS + LEFT), 26.0, 0)
    assert sorted(c[4] for c in left) == sorted(LEFT)


def test_leftover_caps_items_keeping_largest():
    left = v6.vt_leftover(_cands(ATLAS + LEFT), 30.0, 5)
    assert [c[4] for c in left] == [28.6, 25.9, 18.2, 18.0, 16.1]


def test_leftover_filter_off_returns_none():
    assert v6.vt_leftover(_cands(LEFT), 0.0, 16) is None


def test_vt_tip_from_leftover_not_round(env, monkeypatch):
    # было: 2% × $22k / 3.654M → потолок 20 gwei на любой крупный раунд; теперь — доля остатков
    monkeypatch.setattr(config, "V6_VT_MIN_PRIZE_USD", 25.0, raising=False)
    st = _st(plans=1)
    st["prize"] = 22_034.0
    st["vt_plans"] = [{"calldata": b"\x02" * 8, "gas": 1_400_000, "pair": "cbXRP/USDC"}]
    st["vt_prize"] = 134.0
    st["vt_n"] = 14
    assert v6.vt_value(st) == 134.0
    assert v6._vt_start(st) == "sent"
    assert env["watch"][0][1]["gas_total"] == 1_400_000      # лимит — короткой пачки, не всего раунда


def test_vt_skips_round_without_leftover(env):
    st = _st(plans=1)
    st["prize"] = 5_000.0
    st["vt_plans"], st["vt_prize"], st["vt_n"] = [], 0.0, 0
    assert v6._vt_start(st) == "skip" and env["sent"] == []
    st["vt_plans"] = [{"calldata": b"\x02" * 8, "gas": 600_000, "pair": "x"}]
    st["vt_prize"] = 0.5                                      # пыль — пустая посадка дороже
    assert v6._vt_start(st) == "skip" and env["sent"] == []


def test_vt_value_falls_back_to_round_without_filter():
    assert v6.vt_value({"prize": 500.0}) == 500.0
    assert v6.vt_value({"prize": 500.0, "vt_prize": None}) == 500.0


def test_value_tip_cbxrp_2299_leftover():
    # $134 × 35% / ($2222 × 1.4M) ≈ 15 gwei — выше 0xabb0 (9.99), ниже 0xa27e (18.75)
    assert v6.value_tip_gwei(134, 1_400_000, 2222, 0.35, 1.0, 20.0) == pytest.approx(15.08, rel=1e-2)


def test_pool_explicit_exclude(monkeypatch):
    from core.adapters.base import ProtocolAdapter

    class A:
        def __init__(self, a):
            self.address = a

    class _Ad:
        pool_operators = ProtocolAdapter.pool_operators
    ad = _Ad()
    ad._operators = [A("0x1C1370931B3e893e13e03f3A50907db7c5024a64"),
                     A("0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B"),
                     A("0xEdbd00e52545161E682F92Bf1D0C81355F533C19")]
    ad._primary_account = None
    monkeypatch.setattr(config, "VT2_ENABLED", False)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", ())
    monkeypatch.setattr(config, "OP_POOL_EXCLUDE", ("0x3f41272bb1776dc9dcd10b097321eeea8366cc0b",
                                                    "0xedbd00e52545161e682f92bf1d0c81355f533c19"))
    assert [a.address for a in ad.pool_operators] == ["0x1C1370931B3e893e13e03f3A50907db7c5024a64"]
    monkeypatch.setattr(config, "OP_POOL_EXCLUDE", ())
    assert len(ad.pool_operators) == 3


def test_leftover_default_covers_cbxrp_2300():
    # VTA2: блок 53774050 — Atlas 10 целей (мин. $93.4), вне Atlas 19 (макс. $67.7, всего $318)
    import config
    atlas = [16000.0, 2000.0, 1500.0, 900.0, 700.0, 400.0, 300.0, 150.0, 120.0, 93.4]
    others = [70.8, 68.3, 38.2, 30.0, 25.0, 20.0, 11.4, 10.1, 8.2, 5.6]
    left = v6.vt_leftover(_cands(atlas + others), float(config.V6_VT_LEFTOVER_MAX_USD), 16)
    got = [c[4] for c in left]
    assert 70.8 in got and 68.3 in got and 38.2 in got
    assert 93.4 in got and 120.0 not in got          # цель Atlas у границы — пачка отсеет на цепи
