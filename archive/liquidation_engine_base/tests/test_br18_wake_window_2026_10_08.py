"""
BR18 (каскад 08.10, wake p50 170 / p90 478 / max 1029 мс):
  BR18a — кандидаты Morpho скользящим окном вместо пачек с барьером (пачка ждала самого
          медленного confirm, 3-я пачка получала wake ~1 с);
  BR18b — порядок: сначала ликвидируемые по прокси по убыванию долга, затем здоровые у
          границы, зомби в хвосте.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import workers.sniper_loop as sl


def test_slow_candidate_does_not_block_the_rest():
    """Пачка из 2 слотов: кандидат 0 медленный (0.3 с), остальные быстрые. В окне
    кандидаты 1..5 стартуют, не дожидаясь нулевого; в пачках №2..5 ждали бы его."""
    starts = {}
    t0 = time.perf_counter()

    async def run_one(i):
        starts[i] = time.perf_counter() - t0
        await asyncio.sleep(0.3 if i == 0 else 0.01)
        return False

    asyncio.run(sl._morpho_dispatch(6, run_one, max_fire=10, parallel=2))
    assert max(starts[i] for i in range(1, 6)) < 0.15


def test_cap_stops_taking_new_candidates():
    taken = []

    async def run_one(i):
        taken.append(i)
        await asyncio.sleep(0.001)
        return True

    n = asyncio.run(sl._morpho_dispatch(20, run_one, max_fire=3, parallel=2))
    assert n >= 3 and len(taken) <= 4          # кап проверяется перед каждым взятием


def test_errors_are_reported_and_do_not_stop_window():
    errs = []

    async def run_one(i):
        if i == 1:
            raise RuntimeError("boom")
        return i == 3

    n = asyncio.run(sl._morpho_dispatch(5, run_one, max_fire=10, parallel=2,
                                        on_error=lambda i, e: errs.append(i)))
    assert errs == [1] and n == 1


def _p(liq, debt):
    return SimpleNamespace(liq_price=liq, debt_symbol="USDC", debt_amount=debt)


def test_rank_liquidatable_by_prize_first():
    positions = {
        "0xnear_healthy": _p(2998.0, 50_000.0),   # hf ≈ 1.0007 — здорова
        "0xsmall_liq":    _p(3005.0, 100.0),      # hf ≈ 0.9983
        "0xbig_liq":      _p(3020.0, 40_000.0),   # hf ≈ 0.9934
        "0xzombie":       _p(1e20, 1e6),
    }
    with patch.object(sl, "_MORPHO_RANK_BY_PRIZE", True):
        order = [b for b, _, _ in sl._rank_morpho_candidates(positions, 3000.0)]
    assert order == ["0xbig_liq", "0xsmall_liq", "0xnear_healthy", "0xzombie"]


def test_rank_flag_off_keeps_old_order():
    # hf 1.0002 (|Δ|=0.0012) против 0.995 (|Δ|=0.004): старый ключ ставит ЗДОРОВУЮ первой.
    positions = {"0xnear_healthy": _p(2999.4, 50_000.0), "0xliq": _p(3015.0, 100.0)}
    with patch.object(sl, "_MORPHO_RANK_BY_PRIZE", False):
        order = [b for b, _, _ in sl._rank_morpho_candidates(positions, 3000.0)]
    assert order[0] == "0xnear_healthy"          # как было: ближе к 0.999
    with patch.object(sl, "_MORPHO_RANK_BY_PRIZE", True):
        order = [b for b, _, _ in sl._rank_morpho_candidates(positions, 3000.0)]
    assert order[0] == "0xliq"                   # BR18b: ликвидируемая первой


# ── BR18c: все активы тика — один ранжированный список ───────────────────────────
def test_merged_candidates_rank_across_assets_and_dedup():
    big_ada = SimpleNamespace(liq_price=1.0, debt_amount=50_000.0, debt_symbol="USDC")
    small_xrp = SimpleNamespace(liq_price=1.0, debt_amount=100.0, debt_symbol="USDC")
    dual = SimpleNamespace(liq_price=1.0, debt_amount=7_000.0, debt_symbol="USDC")
    by_asset = {
        "cbXRP": [("0xsmall", small_xrp, 0.995), ("0xdual", dual, 0.99)],
        "cbADA": [("0xbig", big_ada, 0.998), ("0xdual", dual, 0.999)],
    }
    with patch.object(sl, "_MORPHO_RANK_BY_PRIZE", True), \
         patch.object(sl, "_morpho_candidates_for_asset", lambda a, p: list(by_asset[a])), \
         patch.object(sl, "_morpho_loan_leg_count", lambda a, c: 0):
        out = sl._morpho_merged_candidates(["cbXRP", "cbADA", "NOPRICE"],
                                           lambda a: None if a == "NOPRICE" else 1.0)
    assert [(a, c[0]) for a, _p, c in out] == [("cbADA", "0xbig"), ("cbXRP", "0xdual"),
                                               ("cbXRP", "0xsmall")]
