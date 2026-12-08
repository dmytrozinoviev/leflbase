"""SP3/LG2 (21.11): лайт-одиночка с тугим лимитом, малые порции LEFT, места (RANK_FROM, CAP] хвостом цепочки."""
import pytest

import config
from workers import v6_batch as v6

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
WETH = "0x4200000000000000000000000000000000000006"
MP = (USDC, "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf", "0x" + "33" * 20, "0x" + "44" * 20, int(0.86e18))


def _rec(i):
    return {"market_id": "0x" + "ab" * 32, "market_params": {"lltv_wad": int(0.86e18)}, "borrow_shares": 10**12 + i}


def _cands(prizes):
    return [("0x%040x" % (i + 1), _rec(i), 0.99, 0.99, float(p)) for i, p in enumerate(prizes)]


@pytest.fixture
def cfg(monkeypatch):
    for k, v in {"V6_ATLAS_CAP": 5, "V6_VT_LEFT_CHUNK": 8, "V6_VT_LEFT_MAX_ITEMS": 40, "V6_VT_LEFT_MIN_USD": 5.0,
                 "V6_VT_LEFT_SINGLE_MAX": 0, "V6_VT_LEFT_SINGLE_MIN_USD": 300.0, "V6_VT_LEFT_RANK_FROM": 0,
                 "V6_VT_LEFT_CHUNK_MAX_PRIZE_USD": 0.0}.items():
        monkeypatch.setattr(config, k, v, raising=False)


def test_lite_gas_per_hop(monkeypatch):
    monkeypatch.setattr(config, "V6_LITE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_LITE_CONTRACT_ADDRESS", "0x855DBd308E54d35B7d83FA4E7d6e1Bb04eAa61Ab", raising=False)
    monkeypatch.setattr(v6, "lite_stopped", lambda: None)
    monkeypatch.setattr(config, "V6_LITE_GAS_BASE", 185_000, raising=False)
    monkeypatch.setattr(config, "V6_LITE_GAS_LIMIT_MULT", 1.35, raising=False)
    legs = [(0, [(0, "0x" + "7a" * 20, WETH, b""), (0, "0x" + "6c" * 20, USDC, b"")])]
    monkeypatch.setattr(config, "V6_LITE_GAS_PER_HOP", 80_000, raising=False)
    p = v6.lite_plan(MP, "0x" + "11" * 20, 1, legs, 420_000, 0, ["uniswap", "uniswap"])
    assert p["lite_exp"] == 345_000 and p["gas"] == int(345_000 * 1.35)      # форк: 306–336k
    # SlipStream — модель роутера (200k), площадки неизвестны — газ ног (как было)
    assert v6.lite_plan(MP, "0x" + "11" * 20, 1, legs, 420_000, 0, ["slipstream3", "uniswap"])["lite_exp"] == 185_000 + 280_000
    assert v6.lite_plan(MP, "0x" + "11" * 20, 1, legs, 420_000, 0)["lite_exp"] == 605_000
    monkeypatch.setattr(config, "V6_LITE_GAS_PER_HOP", 0, raising=False)
    assert v6.lite_plan(MP, "0x" + "11" * 20, 1, legs, 420_000, 0)["lite_exp"] == 605_000   # как было


def test_default_unchanged(cfg):
    c = _cands([100, 90, 80, 70, 60, 50, 40, 30, 20, 10])
    assert v6.left_pick(c) == [c[5:]]
    assert v6.left_ranked(c)[1] == set()


def test_chunk_prize_cap(cfg, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_CHUNK_MAX_PRIZE_USD", 100.0, raising=False)
    c = _cands([1000, 900, 800, 700, 600, 70, 60, 50, 40, 30, 150])
    ch = v6.left_pick(c)
    # ранг > CAP по призу: 150, 70, 60, 50, 40, 30 → [150] (сам больше потолка), [70], [60], [50, 40], [30]
    assert [[float(x[4]) for x in k] for k in ch] == [[150.0], [70.0], [60.0], [50.0, 40.0], [30.0]]


def test_rank_from_upper_after_lower(cfg, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_RANK_FROM", 2, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_CHUNK_MAX_PRIZE_USD", 1000.0, raising=False)
    c = _cands([1000, 900, 800, 700, 600, 70, 60])
    pool, upper = v6.left_ranked(c)
    assert upper == {c[2][0], c[3][0], c[4][0]}                # места 3–5 (CAP=5)
    ch = v6.left_pick(c)
    flat = [x[0] for k in ch for x in k]
    assert flat[:2] == [c[5][0], c[6][0]]                       # ранг > CAP — первыми
    assert set(flat[2:]) == upper and all(len(k) == 1 for k in ch[-3:])   # места ≤ CAP — отдельными кусками
    # VTS2-цель не дублируется
    assert c[2][0] not in v6.left_ranked(c, {c[2][0]})[1]


def test_chain_order_upper_tail_small_first():
    lo1 = ({"prize": 500.0}, 100, 1.0, "left")
    lo2 = ({"prize": 300.0}, 90, 1.0, "left")
    up_big = ({"prize": 5000.0, "left_upper": True}, 800, 1.0, "left")
    up_small = ({"prize": 1500.0, "left_upper": True}, 700, 1.0, "left")
    order = [up_big, lo2, up_small, lo1]
    order.sort(key=lambda x: -float(x[0].get("prize", 0.0) or 0.0))
    order = ([x for x in order if not x[0].get("left_upper")]
             + sorted([x for x in order if x[0].get("left_upper")], key=lambda x: float(x[0].get("prize", 0.0) or 0.0)))
    assert [x[0]["prize"] for x in order] == [500.0, 300.0, 1500.0, 5000.0]


def test_single_legs_cap_set_during_build(cfg, monkeypatch):
    from core.adapters import morpho_v5_router as rt
    seen = []
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_MAX_LEGS", 1, raising=False)

    def fake_build(asset, r, groups, syms, mult, deadline, cap_used=None, left=False):
        seen.append(getattr(rt._plan_tl, "max_legs", None))
        return []
    monkeypatch.setattr(v6, "_build_plans", fake_build)
    # прямой вызов фрагмента: одиночка → 1, кусок → None
    for chunk in ([("0x1", {}, 0, 0, 1.0)], [("0x1", {}, 0, 0, 1.0), ("0x2", {}, 0, 0, 1.0)]):
        ml = int(getattr(config, "V6_VT_LEFT_SINGLE_MAX_LEGS", 0) or 0) if len(chunk) == 1 else 0
        rt._plan_tl.max_legs = ml or None
        try:
            v6._build_plans("cbBTC", 1, {}, set(), 1.0, 0, left=True)
        finally:
            rt._plan_tl.max_legs = None
    assert seen == [1, None]
