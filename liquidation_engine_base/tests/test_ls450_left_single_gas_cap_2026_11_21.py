"""LS450 (21.11): LEFT — только одиночки, лимит газа одиночки ≤ V6_VT_LEFT_SINGLE_GAS_CAP (тяжёлые маршруты — вон)."""
import pytest

import config
from workers import v6_batch as v6


def _rec(i):
    return {"market_id": "0x" + "ab" * 32, "market_params": {"lltv_wad": int(0.86e18)}, "borrow_shares": 10**12 + i}


def _cands(prizes):
    return [("0x%040x" % (i + 1), _rec(i), 0.99, 0.99, float(p)) for i, p in enumerate(prizes)]


@pytest.fixture
def cfg(monkeypatch):
    for k, v in {"V6_VT_LEFT_SINGLE_GAS_CAP": 450_000, "V6_VT_LEFT_SINGLE_GAS_MARGIN": 1.15}.items():
        monkeypatch.setattr(config, k, v, raising=False)


def _p(gas, lite_exp=0, lite=True):
    return {"pair": "cbBTC/USDC", "gas": gas, "n": 1, **({"lite": True, "lite_exp": lite_exp} if lite else {})}


def test_cap_off_unchanged(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_GAS_CAP", 0, raising=False)
    ps = [_p(900_000, lite=False), _p(466_000, 345_000)]
    assert v6.left_single_cap(ps) == ps


def test_lite_two_uni_hops_capped_to_450k(cfg):
    out = v6.left_single_cap([_p(465_750, 345_000)])          # (185k + 2×80k) × 1.35
    assert len(out) == 1 and out[0]["gas"] == 450_000


def test_lite_light_route_keeps_own_lower_limit(cfg):
    out = v6.left_single_cap([_p(357_750, 265_000)])          # 1 хоп Uniswap
    assert out[0]["gas"] == 357_750


def test_heavy_routes_dropped(cfg):
    ps = [_p(1_200_000, lite=False),                             # V7 одиночка
          _p(627_750, 465_000),                                  # хоп SlipStream: 185k + 280k
          _p(573_750, 425_000)]                                  # 3 хопа Uniswap: 425k × 1.15 > 450k
    before = v6._stats["skips"].get("left_single_gas_cap", 0)
    assert v6.left_single_cap(ps, "cbBTC", 1) == []
    assert v6._stats["skips"]["left_single_gas_cap"] == before + 3


def test_chunk_one_gives_singles_only(monkeypatch):
    for k, v in {"V6_ATLAS_CAP": 5, "V6_VT_LEFT_CHUNK": 1, "V6_VT_LEFT_MAX_ITEMS": 40, "V6_VT_LEFT_MIN_USD": 5.0,
                 "V6_VT_LEFT_SINGLE_MAX": 3, "V6_VT_LEFT_SINGLE_MIN_USD": 300.0, "V6_VT_LEFT_RANK_FROM": 0,
                 "V6_VT_LEFT_CHUNK_MAX_PRIZE_USD": 2500.0}.items():
        monkeypatch.setattr(config, k, v, raising=False)
    c = _cands([9000, 8000, 7000, 6000, 5000, 1200, 900, 400, 60, 20])
    ch = v6.left_pick(c)
    assert all(len(k) == 1 for k in ch)
    assert [float(k[0][4]) for k in ch] == [1200.0, 900.0, 400.0, 60.0, 20.0]
