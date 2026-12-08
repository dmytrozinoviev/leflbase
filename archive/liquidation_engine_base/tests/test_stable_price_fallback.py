"""D4 (fixplan 2026-08-14) — get_price() по стейблам больше не отдаёт None.

Тихая дыра: у стейблов на Base нет записи в CHAINLINK_FEEDS (движок и так считает их
$1 через config.STABLECOINS), поэтому `get_price("USDC")` возвращал None. При этом
morpho_hf_worker честно шлёт notify_update("USDC") по стейбл-коллатеральному рынку, а
sniper_loop глушит такой тик первой же строкой `if not price or price <= 0: continue` —
тик уходил в никуда, БЕЗ строки в skip-логе. Крупных стейбл-коллатеральных рынков на
Base сейчас нет, но появится один — файра не будет и причины в логах тоже.
"""

from __future__ import annotations

import pytest

import config
from cache import price_cache as pc


@pytest.mark.parametrize("symbol", sorted(config.STABLECOINS))
def test_every_stablecoin_prices_at_one_dollar(symbol):
    assert pc.get_price(symbol) == pytest.approx(1.0)


def test_legacy_lusd_frax_fallback_preserved():
    assert pc.get_price("LUSD") == pytest.approx(1.0)
    assert pc.get_price("FRAX") == pytest.approx(1.0)


def test_a_live_price_still_wins_over_the_fallback():
    """Депег стейбла обязан быть видим — статический $1 не должен перебивать фид."""
    pc.update_price("USDC", 0.94)
    try:
        assert pc.get_price("USDC") == pytest.approx(0.94)
    finally:
        pc.update_price("USDC", 1.0)


def test_unknown_symbol_is_still_none():
    """Фолбэк не превращается в «всё стоит доллар» — неизвестный тикер по-прежнему None."""
    assert pc.get_price("NOT_A_TOKEN") is None


def test_tracked_feed_without_a_price_is_not_faked():
    """У фидовых символов нулевой плейсхолдер остаётся нулём (потребитель отбросит тик),
    а не подменяется выдуманной ценой."""
    assert "WETH" in config.CHAINLINK_FEEDS
    assert "WETH" not in pc._STATIC_PRICE_FALLBACK
