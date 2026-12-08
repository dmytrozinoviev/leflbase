"""
test_sniper_state.py — константы sniper_state.

Простые проверки что Phase 0 рефактор не сломал значения.
"""

import pytest

pytestmark = pytest.mark.unit


def test_max_tx_per_tick():
    from workers.sniper_state import MAX_TX_PER_TICK
    assert MAX_TX_PER_TICK == 3


def test_price_drift_max():
    from workers.sniper_state import PRICE_DRIFT_MAX
    assert PRICE_DRIFT_MAX == pytest.approx(0.02)


def test_pre_compute_ttl():
    from workers.sniper_state import PRE_COMPUTE_TTL
    assert PRE_COMPUTE_TTL == 180


def test_liq_price_max_age():
    from workers.sniper_state import LIQ_PRICE_MAX_AGE_SEC
    assert LIQ_PRICE_MAX_AGE_SEC == pytest.approx(120.0)


def test_max_candidates_per_tick():
    from workers.sniper_state import MAX_CANDIDATES_PER_TICK
    assert MAX_CANDIDATES_PER_TICK == 10


def test_skip_log_interval():
    from workers.sniper_state import SKIP_LOG_INTERVAL
    assert SKIP_LOG_INTERVAL == pytest.approx(60.0)
