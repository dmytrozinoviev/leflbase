"""
test_liquidation_index_ranking.py — FIX-4.3 (C8, аудит пролива 06-05).

get_nearest(ref_price=...) — urgency-ранжирование: boundary-позиции
(ratio = ref_price/liq_price ≈ 0.999) первыми, глубоко подводные зомби
(ratio < 0.97) и liq_price<=0 в хвосте. Без ref_price — прежний порядок
liq_price DESC (его требует hf_worker near-scan).
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from cache import liquidation_index as li

pytestmark = pytest.mark.unit

ASSET = "TESTASSET_43"


class _Pos:
    def __init__(self, liq_price: float):
        self.liq_price = liq_price


def _seed(entries: dict[str, float]):
    for borrower, liq in entries.items():
        li.add_position(ASSET, borrower, _Pos(liq))


def setup_function(_):
    with li._lock:
        li._liq_map.pop(ASSET, None)
        li._liq_heap.pop(ASSET, None)
        li._heap_dirty.pop(ASSET, None)


teardown_function = setup_function


def test_default_order_liq_desc_unchanged():
    _seed({"a": 100.0, "b": 300.0, "c": 200.0})
    assert li.get_nearest(ASSET, 10) == ["b", "c", "a"]


def test_ref_price_boundary_first_zombie_tail():
    # price=1000: boundary liq=1001 (ratio 0.999) → первый;
    # liq=1010 (ratio 0.990) → второй; зомби liq=2000 (ratio 0.5) → хвост,
    # хотя по старому liq-DESC порядку зомби был бы ПЕРВЫМ.
    _seed({"boundary": 1001.0, "near": 1010.0, "zombie": 2000.0})
    assert li.get_nearest(ASSET, 10, ref_price=1000.0) == ["boundary", "near", "zombie"]


def test_ref_price_zombie_excluded_by_limit():
    _seed({"boundary": 1001.0, "near": 1010.0, "zombie": 2000.0})
    assert li.get_nearest(ASSET, 2, ref_price=1000.0) == ["boundary", "near"]


def test_ref_price_not_yet_liquidatable_ranked_by_proximity():
    # ratio>1 (ещё не ликвидируемые) ранжируются той же близостью к 0.999:
    # liq=999 (ratio 1.001, key 0.002) перед liq=950 (ratio 1.0526, key 0.0536).
    _seed({"close_above": 999.0, "far_above": 950.0})
    assert li.get_nearest(ASSET, 10, ref_price=1000.0) == ["close_above", "far_above"]


def test_ref_price_zero_liq_price_tail():
    _seed({"no_liq": 0.0, "boundary": 1001.0})
    assert li.get_nearest(ASSET, 10, ref_price=1000.0) == ["boundary", "no_liq"]


def test_ref_price_none_falls_back_to_desc():
    _seed({"a": 100.0, "b": 300.0})
    assert li.get_nearest(ASSET, 10, ref_price=None) == ["b", "a"]
