"""15.10: промахи cbZEC писались `no_swap_route` по статическому config.has_any_swap_route, а гейт
при активном v5 пропускал их по таблице пулов v5. Теперь у гейта и у учёта промахов одна проверка."""

from __future__ import annotations

import inspect
from unittest.mock import patch

import config
import core.adapters.morpho_v5_router as v5r
import services.morpho_discovery as disc
from core.adapters.morpho_adapter import MorphoAdapter, morpho_has_swap_route


def test_v5_table_route_wins_over_static_config():
    with patch.object(config, "morpho_v5_active", lambda: True), \
         patch.object(config, "MORPHO_COLLATERAL_WHITELIST", [], create=True), \
         patch.object(v5r, "has_route", lambda c, l: c == "cbZEC"), \
         patch.object(config, "has_any_swap_route", lambda c, l: False):
        assert morpho_has_swap_route("cbZEC", "USDC") is True
        assert morpho_has_swap_route("JitoSOL", "USDC") is False
        assert MorphoAdapter.has_swap_route(object.__new__(MorphoAdapter), "cbZEC", "USDC") is True


def test_discovery_uses_gate_route_check():
    src = inspect.getsource(disc)
    assert "morpho_has_swap_route(coll_sym, loan_sym)" in src
    assert "config.has_any_swap_route(coll_sym, loan_sym)" not in src
