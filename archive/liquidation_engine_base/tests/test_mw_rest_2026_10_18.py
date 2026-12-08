"""MW-REST (18.10.2026): добор остатка после первой ликвидации — разлок 15.02 (setFeed cbETH −99.95%).

Пробник `scripts/mw_gov_feb_rest.py`: повторные ликвидации ≈ $405k по рынку, 75 из 98 на +2…+15 бл. от предыдущей
(SF раз в 30 с достаёт $3.5k); залог cbETH по оракулу ≈ $0 → пара по премии оракула последняя, фильтр пыли SF режет $158k.
PAIR_BY_PLAN — пара и пыль по плану; STANDING_ON_LIQ — повтор в следующем тике после LiquidateBorrow.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import config
from services.moonwell_book import EV, MoonwellBook
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

EXP = 10 ** 18
B = "0x" + "42" * 20


def _pair(sym, gross):
    return {"coll_sym": sym, "loan_sym": "USDC", "m_loan": "l", "m_coll": sym, "p_loan": EXP * 10 ** 12,
            "gross_usd": gross}


def _pl(est):
    return {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": 1_500_000, "gas_usd": 0.01, "est_usd": est}


def _book(liquidated=None):
    return SimpleNamespace(_lock=threading.Lock(), markets={}, liquidation_incentive=int(1.08 * EXP),
                           markets_block=99, liquidated=dict(liquidated or {}))


def test_best_plan_picks_market_value_not_oracle_order():
    """0x88e57c01: по оракулу WETH/USDC ($4.4k), а залог cbETH по рынку $188k."""
    weth, cbeth = _pair("WETH", 4419.0), _pair("cbETH", -30.0)
    est = {"WETH": 4280.0, "cbETH": 150_000.0}
    with patch.object(shot, "plan", lambda p, _m, **k: _pl(est[p["coll_sym"]])):
        with patch.object(config, "MOONWELL_PAIR_BY_PLAN", True):
            pl, pair, _ = shot.best_plan([weth, cbeth], {})
            assert pair is cbeth and pl["est_usd"] == 150_000.0
        with patch.object(config, "MOONWELL_PAIR_BY_PLAN", False):     # откат: первая с маршрутом
            assert shot.best_plan([weth, cbeth], {})[1] is weth


def test_best_plan_skips_no_route_and_keeps_first_error():
    a, b = _pair("AERO", 10.0), _pair("WETH", 5.0)

    def fake(p, _m, **k):
        if p is a:
            raise shot.NoRoute("нет маршрута", "no_route")
        return _pl(3.0)
    with patch.object(shot, "plan", fake), patch.object(config, "MOONWELL_PAIR_BY_PLAN", True):
        pl, pair, _ = shot.best_plan([a, b], {})
        assert pair is b
    with patch.object(shot, "plan", lambda *x, **k: (_ for _ in ()).throw(shot.NoRoute("x", "no_route"))):
        pl, _, err = shot.best_plan([a, b], {})
        assert pl is None and err.reason == "no_route"


def test_cand_pairs_respects_fallback_rollback():
    cand = {"pair": _pair("WETH", 1.0), "alts": [_pair("cbETH", -1.0)]}
    with patch.object(config, "MOONWELL_PAIR_FALLBACK", True):
        assert len(shot.cand_pairs(cand)) == 2
    with patch.object(config, "MOONWELL_PAIR_FALLBACK", False):
        assert shot.cand_pairs(cand) == [cand["pair"]]


def test_standing_dust_by_plan():
    """Повтор 0xedb0c9bb k=2: оракул $3.03, рынок $65k — при PAIR_BY_PLAN не пыль."""
    cand = {"borrower": B, "pair": _pair("cbETH", 3.03), "alts": []}
    with patch.object(shot, "plan", lambda *a, **k: _pl(65_000.0)):
        with patch.object(config, "MOONWELL_PAIR_BY_PLAN", True):
            assert mw._standing_value(_book(), cand) == 65_000.0
        with patch.object(config, "MOONWELL_PAIR_BY_PLAN", False):
            assert mw._standing_value(_book(), cand) == 3.03


def _run(book, state, times, *, on_liq=True, sf=7):
    cand = {"borrower": B, "pair": _pair("cbETH", 3.0), "alts": [], "hf": 0.5}
    with patch.object(config, "MOONWELL_REACTIVE", True), \
         patch.object(config, "MOONWELL_STANDING_RETRY_SEC", 30.0), \
         patch.object(config, "MOONWELL_STANDING_MIN_USD", 5.0), \
         patch.object(config, "MOONWELL_STANDING_ON_LIQ", on_liq), \
         patch.object(config, "MOONWELL_PAIR_BY_PLAN", True), \
         patch.object(config, "moonwell_mode", lambda: "shadow"), \
         patch("workers.moonwell_worker._snapshot",
               return_value=({B: SimpleNamespace(borrow={"x": 1})}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", return_value=sf), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch.object(shot, "plan", lambda *a, **k: _pl(65_000.0)), \
         patch("workers.moonwell_shot.submit") as submit:
        for t in times:
            mw._reactive(book, state, ts=int(t), now=t)
    return submit.call_count


def test_liquidation_event_retries_inside_standing_window_once():
    state = mw.WorkerState()
    book = _book()
    assert _run(book, state, [100.0]) == 1                  # первое наблюдение под водой (SF)
    book.liquidated[B] = 42194668                           # чужая ликвидация через 4 с
    assert _run(book, state, [104.0]) == 1                  # остаток — сразу, без 30 с
    assert _run(book, state, [106.0]) == 0                  # то же событие — один раз
    book.liquidated[B] = 42194670
    assert _run(book, state, [108.0]) == 1


def test_liquidation_event_rollback_and_healthy():
    state = mw.WorkerState()
    book = _book({B: 5})
    assert _run(book, state, [100.0], on_liq=False) == 1
    book.liquidated[B] = 6
    assert _run(book, state, [104.0], on_liq=False) == 0    # откат: ждём STANDING_RETRY_SEC
    state2 = mw.WorkerState()
    assert _run(_book({B: 6}), state2, [100.0], sf=0) == 0  # добрали — позиция здорова


def test_book_records_liquidated_borrower_block():
    book = MoonwellBook(lambda *a, **k: b"", log=lambda x: None)
    liquidator, borrower = "11" * 20, "42" * 20
    data = "0x" + "00" * 12 + liquidator + "00" * 12 + borrower + "00" * 96
    book.accounts["0x" + borrower] = SimpleNamespace()
    book.apply_log({"topics": [EV["LiquidateBorrow"]], "data": data, "blockNumber": hex(42194668)})
    book.apply_log({"topics": [EV["LiquidateBorrow"]], "data": data, "blockNumber": 42194667})
    assert book.liquidated == {"0x" + borrower: 42194668}
    assert "0x" + borrower in book.dirty
