"""CRP + MTG3 (09.11.2026): пополнение кэша сухого рынка пушем Mint/RepayBorrow; «почему» в TG — по книге до ликвидации.

Случай: 0x2e29 cbBTC→USDC, Mint 0.044 cbBTC в 55115241#30, конкурент 55115243#2, наш тик — 55115245;
TG «HF=1.060 — не кандидат» при HF 0.997 на цепи (rest push применил ликвидацию раньше on_log).
"""
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import config
from workers import moonwell_tg as mwtg
from workers import moonwell_worker as mw

M = "0x" + "f8" * 20
B = "0x" + "2e" * 20


def _mk(cash=2, price=10 ** 28 * 74_000, symbol="cbBTC"):
    return SimpleNamespace(m=M, cash=cash, price=price, total_supply=10 ** 12, total_borrows=10 ** 8, symbol=symbol)


class _Book:
    def __init__(self, mk):
        self._lock = threading.Lock()
        self.markets = {M: mk}
        self.accounts = {B: SimpleNamespace(borrow={"x": 1}, m_balance={M: 5}),
                         "0x" + "11" * 20: SimpleNamespace(borrow={}, m_balance={M: 5}),
                         "0x" + "22" * 20: SimpleNamespace(borrow={"x": 1}, m_balance={"0xother": 5})}


def _w(*xs):
    return "0x" + "".join(f"{x:064x}" for x in xs)


def _drain():
    while not mw._cash_q.empty():
        mw._cash_q.get_nowait()


def test_on_cash_push_queues_only_dry_market(monkeypatch):
    """MWCL (13.11): кэш применяется к книге сразу в потоке фида; в очередь — только переход «сухо → кэш»."""
    monkeypatch.setattr(config, "MOONWELL_CASH_PUSH", True)
    monkeypatch.setattr(mw, "enabled", lambda: True)
    monkeypatch.setattr(config, "MOONWELL_NO_CASH_USD", 1.0)
    _drain()
    mw._cash_ledger.clear()
    book = _Book(_mk(cash=2))                       # 2 сатоши ≈ $0.0015 — сухой
    monkeypatch.setattr(mw, "_book", book)
    mw.on_cash_push({"address": M, "topics": [mw._T_MINT], "data": _w(0xab, 4_415_489, 777), "blockNumber": hex(55115241)})
    m, delta, bn, _t = mw._cash_q.get_nowait()
    assert (m, delta, bn) == (M, {"cash": 4_415_489, "supply": 777}, 55115241)
    assert book.markets[M].cash == 4_415_491 and book.markets[M].total_supply == 10 ** 12 + 777
    mw.on_cash_push({"address": M, "topics": [mw._T_REPAY_BORROW], "data": _w(1, 2, 300, 4, 999), "blockNumber": 9})
    assert mw._cash_q.empty() and book.markets[M].total_borrows == 999   # уже с кэшем — не переход
    mw.on_cash_push({"address": M, "topics": [mw._T_MINT], "data": _w(1, 2, 3), "blockNumber": 9})
    mw.on_cash_push({"address": "0x" + "99" * 20, "topics": [mw._T_MINT], "data": _w(1, 2, 3), "blockNumber": 9})
    assert mw._cash_q.empty()


def test_cash_push_fires_standing_with_that_collateral(monkeypatch):
    from services import base_time as _bt
    from workers import moonwell_shot as shot
    book, state = _Book(_mk(cash=4_415_491)), mw.WorkerState()   # пуш уже применён on_cash_push
    state.cash_dry[M] = True
    seen = {}

    def cands(bk, ts, only):
        seen["only"] = set(only)
        return [{"borrower": B, "pair": {"gross_usd": 39}}]

    monkeypatch.setattr(_bt, "first_block_at", lambda t: 55115241)
    monkeypatch.setattr(_bt, "ts", lambda n: n)
    monkeypatch.setattr(mw, "_candidates", cands)
    monkeypatch.setattr(mw, "_standing_value", lambda bk, c: 39.0)
    calls = []
    monkeypatch.setattr(mw, "_check_liquidatable",
                        lambda *a, **k: calls.append(k.get("accept_no_cash")) or ("no" if len(calls) < 2 else "yes"))
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(config, "MOONWELL_CASH_PUSH_RETRY_SEC", 0.0)
    with patch.object(shot, "submit") as submit:
        res = mw.cash_push_once(book, state, M, {"cash": 4_415_489, "supply": 777}, 55115241)
    assert "fire=1" in res and calls == [True, True]                 # «нет кэша» по latest — принимается
    assert seen["only"] == {B}                                       # без долга / без этого залога — мимо
    assert state.cash_dry[M] is False                                # тик не повторит тот же переход
    assert submit.call_args.kwargs["round_key"][0] == "cash_push" and B in state.reactive_at


def test_cash_push_still_dry(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_NO_CASH_USD", 1.0)
    book, state = _Book(_mk(cash=2)), mw.WorkerState()
    assert mw.cash_push_once(book, state, M, {"cash": 1}, 1).startswith("still_dry")   # выбрали до очереди


def test_cash_push_respects_max_shots_and_dust(monkeypatch):
    from services import base_time as _bt
    from workers import moonwell_shot as shot
    book, state = _Book(_mk(cash=10 ** 8)), mw.WorkerState()
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 1)
    monkeypatch.setattr(_bt, "ts", lambda n: n)
    cs = [{"borrower": f"0x{i:040x}", "pair": {}} for i in range(5)]
    monkeypatch.setattr(mw, "_candidates", lambda bk, ts, only: cs)
    monkeypatch.setattr(mw, "_standing_value", lambda bk, c: 1.0 if c is cs[0] else 50.0)
    monkeypatch.setattr(mw, "_check_liquidatable", lambda *a, **k: "yes")
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(config, "MOONWELL_CASH_PUSH_MAX_SHOTS", 2)
    with patch.object(shot, "submit") as submit:
        res = mw.cash_push_once(book, state, M, {"cash": 10 ** 8}, 1)
    assert submit.call_count == 2 and "dust=1" in res


def test_denim_dispatch_routes_mint(monkeypatch):
    from services import denim_feed as df
    got = []
    monkeypatch.setattr(df, "active", lambda: True)
    monkeypatch.setattr(df._fb, "_block_is_stale", lambda n: False)
    monkeypatch.setattr(df._fb, "_doorbell_seen", lambda s: None)
    monkeypatch.setattr(mw, "on_cash_push", lambda log: got.append(log["topics"][0]))
    df._dispatch([{"topics": [df._T_MW_MINT], "blockNumber": "0x10", "logIndex": "0x1", "data": "0x"},
                  {"topics": [df._T_MW_REPAY], "blockNumber": "0x10", "logIndex": "0x2", "data": "0x"},
                  {"topics": [df._T_MW_REDEEM], "blockNumber": "0x10", "logIndex": "0x3", "data": "0x"},
                  {"topics": [df._T_MW_BORROW], "blockNumber": "0x10", "logIndex": "0x4", "data": "0x"}], time.time())
    assert got == [df._T_MW_MINT, df._T_MW_REPAY, df._T_MW_REDEEM, df._T_MW_BORROW]
    assert df._T_MW_REDEEM == mw._T_REDEEM and df._T_MW_BORROW == mw._T_BORROW
    assert df._T_MW_MINT == mw._T_MINT and df._T_MW_REPAY == mw._T_REPAY_BORROW
    if config.MOONWELL_CASH_PUSH:
        assert df._T_MW_MINT in df._TOPICS and df._T_MW_REPAY in df._TOPICS


def test_tg_why_uses_pre_liquidation_book(monkeypatch):
    """MTG3: rest push запоминает причину до refresh; on_log после refresh берёт её, а не остаток."""
    answers = iter(["в книге, HF=0.997 — не кандидат", "в книге, HF=1.060 — не кандидат"])
    monkeypatch.setattr(mwtg, "_why", lambda book, state, b: next(answers))
    mwtg.remember_pre_liq_why(None, None, B, 55115243)
    mwtg.remember_pre_liq_why(None, None, B, 55115243)               # повтор — не перезаписывает
    assert mwtg._take_pre_why(B, 55115243) == "в книге, HF=0.997 — не кандидат"
    assert mwtg._take_pre_why(B, 55115243) is None


def test_rest_push_remembers_why_before_refresh(monkeypatch):
    from services import base_time as _bt
    order = []

    class _B:
        _lock = threading.Lock()
        accounts, liquidated = {}, {}

        def refresh(self, addrs, block):
            order.append("refresh")

    monkeypatch.setattr(mwtg, "remember_pre_liq_why", lambda *a: order.append("why"))
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 1)
    assert mw.rest_push_once(_B(), mw.WorkerState(), B, 5) == "not_in_book"
    assert order == ["why", "refresh"]
