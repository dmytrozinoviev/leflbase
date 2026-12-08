"""MWE (13.11): 12.11 14:28 wrsETH→USDC 0x9eec3976 $204 «в книге, HF=1.001 — не кандидат», взят 0x5ac9bc14 в N* раунда
WETH 13393 (−0.18%). Две причины: в списке composite стоял rsETH (на Moonwell — wrsETH), и скан раунда отсекал счета без
рынка WETH, хотя composite-цены их залога раунд двигает."""
import pytest

import config
from analysis.moonwell_hf import AccountState, MarketState
from services.moonwell_book import MoonwellBook
from services.moonwell_feeds import FeedInfo, MoonwellFeeds
from workers import moonwell_worker as mw

E18 = 10 ** 18
M_WETH, M_RS, M_USDC = "0xweth", "0xwrseth", "0xusdc"
WHO = "0x9eec3976" + "00" * 16


def _setup(sym="wrsETH"):
    book = MoonwellBook(call=lambda *a: b"", log=lambda *a: None)
    book.markets = {
        M_WETH: MarketState(m=M_WETH, symbol="WETH", cf=84 * 10 ** 16, price=1989_430 * 10 ** 15, exchange_rate=E18,
                            cash=10 ** 24),
        M_RS: MarketState(m=M_RS, symbol=sym, cf=80 * 10 ** 16, price=2100_000 * 10 ** 15, exchange_rate=E18,
                          cash=10 ** 24),
        M_USDC: MarketState(m=M_USDC, symbol="USDC", cf=88 * 10 ** 16, price=10 ** 30, exchange_rate=E18,
                            cash=10 ** 13),
    }
    book.close_factor, book.liquidation_incentive = 5 * 10 ** 17, 108 * 10 ** 16
    # долг $3,040×2 USDC, залог wrsETH так, что HF = 1.001 до раунда
    debt = 6_080 * 10 ** 6
    debt_usd = debt * 10 ** 30 // E18
    coll = debt_usd * 1001 // 1000 * E18 // (80 * 10 ** 16) * E18 // (2100_000 * 10 ** 15)
    book.accounts = {WHO: AccountState(a=WHO, assets_in=(M_RS, M_USDC), m_balance={M_RS: coll},
                                       borrow={M_USDC: debt}, borrow_index_at={})}
    feeds = MoonwellFeeds(call=lambda *a: b"", log=lambda *a: None)
    feeds.by_market = {M_WETH: FeedInfo(m=M_WETH, symbol="WETH", token_decimals=18, feed="0xw", klass="ocr2_wrapper"),
                       M_RS: FeedInfo(m=M_RS, symbol=sym, token_decimals=18, feed="0xr", klass="composite"),
                       M_USDC: FeedInfo(m=M_USDC, symbol="USDC", token_decimals=6, feed="0xu", klass="ocr2_wrapper")}
    return book, feeds


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_COMPOSITE_ETH", True, raising=False)
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", False, raising=False)
    monkeypatch.setattr(mw, "_near", None, raising=False)


NEW_WETH = 1985_840 * 10 ** 15                                     # WETH 13393: 1989.43 → 1985.84


def test_wrseth_repriced_on_eth_round():
    book, feeds = _setup()
    out = mw._with_eth_composites(book, feeds, {M_WETH: NEW_WETH})
    assert out[M_RS] == book.markets[M_RS].price * NEW_WETH // book.markets[M_WETH].price


def test_old_list_missed_wrseth(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_ETH_COMPOSITE_SYMBOLS", ("wstETH", "rETH", "weETH", "rsETH", "cbETH", "ezETH"),
                        raising=False)
    book, feeds = _setup()
    assert M_RS not in mw._with_eth_composites(book, feeds, {M_WETH: NEW_WETH})


def test_round_scan_includes_composite_collateral_account():
    book, feeds = _setup()
    prices = mw._with_eth_composites(book, feeds, {M_WETH: NEW_WETH})
    old = mw._candidates(book, ts=0, prices=prices, round_markets={M_WETH})
    assert old == []                                               # было: счёт без WETH отсечён
    new = mw._candidates(book, ts=0, prices=prices, round_markets={M_WETH} | set(prices))
    assert [c["borrower"] for c in new] == [WHO]
    assert new[0]["pair"]["coll_sym"] == "wrsETH" and new[0]["pair"]["loan_sym"] == "USDC"
