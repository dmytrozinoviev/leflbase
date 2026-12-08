"""MC (24.10): 0x689584e4 cbETH/WETH (долг WETH $36.6k, залог cbETH, на цепи liquidity +$17) — 21 выстрел-пустышка
not_liquidatable. Цена cbETH в Moonwell — composite (курс cbETH/ETH × ETH/USD с того же Dual): на цепи отношение
cbETH/WETH в оракуле постоянно (1.1421168 в блоках 53032460…53034000), а модель раунда двигала только WETH.
"""
import pytest

import config
from analysis.moonwell_hf import AccountState, MarketState
from services.moonwell_book import MoonwellBook
from services.moonwell_feeds import FeedInfo, MoonwellFeeds
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

E18 = 10 ** 18
M_WETH, M_CB, M_USDC = "0xweth", "0xcbeth", "0xusdc"


def _setup():
    book = MoonwellBook(call=lambda *a: b"", log=lambda *a: None)
    book.markets = {
        M_WETH: MarketState(m=M_WETH, symbol="WETH", cf=84 * 10 ** 16, price=2336_656 * 10 ** 15, exchange_rate=E18),
        M_CB: MarketState(m=M_CB, symbol="cbETH", cf=81 * 10 ** 16, price=2668_734 * 10 ** 15, exchange_rate=E18),
        M_USDC: MarketState(m=M_USDC, symbol="USDC", cf=88 * 10 ** 16, price=10 ** 30, exchange_rate=E18),
    }
    feeds = MoonwellFeeds(call=lambda *a: b"", log=lambda *a: None)
    feeds.by_market = {M_WETH: FeedInfo(m=M_WETH, symbol="WETH", token_decimals=18, feed="0xw", klass="dual_wrapper"),
                       M_CB: FeedInfo(m=M_CB, symbol="cbETH", token_decimals=18, feed="0xc", klass="composite"),
                       M_USDC: FeedInfo(m=M_USDC, symbol="USDC", token_decimals=6, feed="0xu", klass="ocr2_wrapper")}
    return book, feeds


@pytest.fixture
def _on(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_COMPOSITE_ETH", True, raising=False)


def test_eth_round_moves_lst_composite_in_same_ratio(_on):
    book, feeds = _setup()
    new_weth = 2326_190 * 10 ** 15                                  # WETH 9780: 2336.656 → 2326.19
    out = mw._with_eth_composites(book, feeds, {M_WETH: new_weth})
    assert out[M_CB] == book.markets[M_CB].price * new_weth // book.markets[M_WETH].price
    assert abs(out[M_CB] / out[M_WETH] - book.markets[M_CB].price / book.markets[M_WETH].price) < 1e-9
    assert M_USDC not in out


def test_correlated_pair_has_no_false_shortfall(_on):
    """Залог cbETH ≈ долг WETH с запасом +$17 (как на цепи) — раунд ETH/USD shortfall не создаёт."""
    book, feeds = _setup()
    mk = book.markets
    debt = 15_742_323_958_173_222_605                              # WETH, как getAccountSnapshot 24.10
    need = (debt * mk[M_WETH].price // E18 + 17 * E18) * E18 // mk[M_CB].cf * E18 // mk[M_CB].price
    acc = AccountState(a="0x689584e4", assets_in=(M_WETH, M_CB), m_balance={M_CB: need},
                       borrow={M_WETH: debt}, borrow_index_at={})
    assert shot.shortfall_at(acc, mk, ts=0) == 0
    for new in (2326_190 * 10 ** 15, 2400_000 * 10 ** 15):         # вниз и вверх
        prices = mw._with_eth_composites(book, feeds, {M_WETH: new})
        assert shot.shortfall_at(acc, mk, ts=0, prices=prices) == 0
        assert shot.shortfall_at(acc, mk, ts=0, prices={M_WETH: new}) > 0 or new < mk[M_WETH].price


def test_flag_off_keeps_old_prices(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_COMPOSITE_ETH", False, raising=False)
    book, feeds = _setup()
    p = {M_WETH: 1}
    assert mw._with_eth_composites(book, feeds, p) is p


def test_non_eth_round_untouched(_on):
    book, feeds = _setup()
    p = {M_USDC: 10 ** 30}
    assert mw._with_eth_composites(book, feeds, p) == p
