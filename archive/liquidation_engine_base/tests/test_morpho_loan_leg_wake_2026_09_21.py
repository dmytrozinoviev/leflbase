"""
LOAN-LEG: горячий путь Morpho обязан просыпаться на тике по ДОЛГОВОЙ ноге (2026-09-21).

Повод. На Morpho оракул рынка — это отношение (коллатераль в единицах займа), поэтому рост
loan-актива роняет HF ровно так же, как падение коллатераля. Отдельный debt-side механизм
Aave (`volatile_debts` / `debt_liq_price` / CROSS_UP_DEBT) рынку не нужен, его тут и нет —
и это правильно. А вот пробуждение нужно, и его не было:

  • `cache.morpho_watchlist` ключуется ТОЛЬКО коллатералем;
  • `_morpho_preconf_fire` и скан-цикл брали кандидатов как `_mwl.get_positions(asset)`;
  • значит на рынке cbBTC/WETH тик по WETH не поднимал НИ ОДНОГО кандидата.

Позицию дотягивал WARM-воркер (`morpho_hf_worker` → `_notify_update(coll)`), то есть уже
после запечатанного блока — preconf-фора ~2с терялась целиком. Тот же класс промаха, что
cbADA 28.08.

Здесь проверяется, что:
  1. кандидат поднимается по долговой ноге и его HF считается ratio-формулой;
  2. потолок MORPHO_LOAN_LEG_WAKE_HF отсекает здоровые позиции (цена горячего пути);
  3. обе ноги сливаются без дублей и пересортировываются по срочности;
  4. preconf-полоса стреляет по активу с ПУСТЫМ коллатеральным бакетом — та самая регрессия;
  5. в гейт уходит коллатераль ПОЗИЦИИ, а не символ тикнувшего актива.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from eth_account import Account

from cache import morpho_asset_index as _aidx
from cache import morpho_record_cache as _mrec
from cache import morpho_watchlist as _mwl

CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
_OPERATOR = Account.from_key("0x" + "22" * 32)


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


def _pos(coll: str, loan: str, liq_price: float):
    return SimpleNamespace(
        liq_price=liq_price, collateral_symbol=coll, debt_symbol=loan,
        liq_price_updated_at=time.time(), onchain_hf=0.0, onchain_hf_at=0.0,
    )


def _record(coll: str, loan: str, coll_tokens: float, borrow_tokens: float,
            lltv: float = 0.92) -> dict:
    """Запись без ratio-якоря → compute_live_hf_morpho идёт по USD-форме:
        hf = coll_tokens × p_coll × lltv / (borrow_tokens × p_loan)"""
    return {
        "collateral_symbol": coll, "debt_symbol": loan, "lltv": lltv,
        "collateral_tokens": coll_tokens, "base_debt_tokens": borrow_tokens,
    }


@pytest.fixture
def market(monkeypatch):
    """Рынок cbBTC/WETH — реальный на Base ($263k долга), коллатераль BTC, заём ETH.

    Отдаёт фабрику: publish(borrower, coll_tokens, borrow_tokens) и подменённые цены.
    Цены правятся через `prices` — их читает `_engine_price_fn`, который
    `_morpho_loan_leg_candidates` импортирует из morpho_gate при КАЖДОМ вызове,
    поэтому monkeypatch на модуль действует."""
    prices = {"cbBTC": 84732.0, "WETH": 2721.8}
    monkeypatch.setattr("workers.morpho_gate._engine_price_fn", lambda s: prices.get(s))

    published: list = []

    def publish(borrower: str, coll_tokens: float, borrow_tokens: float,
                coll: str = "cbBTC", loan: str = "WETH", liq_price: float = 84000.0):
        pos = _pos(coll, loan, liq_price)
        _mwl.add_position(coll, borrower, pos)
        _aidx.set_borrower(borrower, [coll, loan], coll)
        _mrec.put(borrower, _record(coll, loan, coll_tokens, borrow_tokens))
        published.append((coll, borrower))
        return pos

    yield SimpleNamespace(publish=publish, prices=prices)

    for coll, borrower in published:
        _mwl.remove_position(coll, borrower)
        _aidx.remove_borrower(borrower)
        _mrec.remove(borrower)


# ── 1. кандидат по долговой ноге поднимается, HF — ratio ──────────────────────────
def test_loan_leg_candidate_is_raised_with_ratio_hf(market):
    """Тик по WETH. Коллатераль cbBTC не двигался — прокси `price/liq_price` этого не
    увидел бы в принципе. Ratio-HF видит: 1×84732×0.92 / (28×2900) = 0.9597."""
    from workers.sniper_loop import _morpho_loan_leg_candidates

    borrower = _addr(0xCB7C)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.0)
    market.prices["WETH"] = 2900.0

    cands = _morpho_loan_leg_candidates("WETH", exclude=set())

    assert [b for b, _, _ in cands] == [borrower]
    _, pos, hf = cands[0]
    assert hf == pytest.approx((1.0 * 84732.0 * 0.92) / (28.0 * 2900.0))
    assert hf < 1.0
    assert pos.collateral_symbol == "cbBTC", "позиция берётся из бакета СВОЕГО коллатераля"


def test_collateral_leg_tick_is_not_duplicated_into_loan_leg(market):
    """Тик по cbBTC — это коллатеральная нога той же позиции. Долговая ветка обязана
    промолчать, иначе кандидат попадёт в список дважды."""
    from workers.sniper_loop import _morpho_loan_leg_candidates

    borrower = _addr(0xC011)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.0)

    assert _morpho_loan_leg_candidates("cbBTC", exclude=set()) == []


def test_exclude_set_wins_over_loan_leg(market):
    """Заёмщик, уже поднятый коллатеральной веткой, второй раз не добавляется."""
    from workers.sniper_loop import _morpho_loan_leg_candidates

    borrower = _addr(0xE0C1)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.0)
    market.prices["WETH"] = 2900.0

    assert _morpho_loan_leg_candidates("WETH", exclude={borrower}) == []


# ── 2. потолок HF ────────────────────────────────────────────────────────────────
def test_healthy_loan_leg_position_is_filtered_by_ceiling(market):
    """Цена горячего пути: loan-нога WETH — это ВСЕ WETH-займовые рынки сразу
    (~$18M только в LST-парах). Тащить их все в гейт на каждом transmit'е нельзя."""
    from workers.sniper_loop import _morpho_loan_leg_candidates

    borrower = _addr(0x11EA)
    # 1×84732×0.92 / (20×2721.8) = 1.4318 — глубоко здоровая
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=20.0)

    assert _morpho_loan_leg_candidates("WETH", exclude=set()) == []


def test_ceiling_leaves_headroom_for_model_bias(market):
    """Потолок НЕ равен MORPHO_WAKE_HF=1.005. Модельный HF смещён относительно оракула
    рынка в обе стороны, и тугой потолок стал бы новым источником немоты — позиция при
    hf_model=1.012 может быть уже ликвидируемой ончейн."""
    import config
    from workers import sniper_loop as sl

    assert sl._MORPHO_LOAN_LEG_WAKE_HF == pytest.approx(1.02)
    assert sl._MORPHO_LOAN_LEG_WAKE_HF == pytest.approx(
        config.MORPHO_ARMED_ONCHAIN_HF_MAX), "порог общий с армед-очередью"

    borrower = _addr(0xB1A5)
    # 1×84732×0.92 / (28.32×2721.8) = 1.0113 — между 1.005 и 1.02
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.32)
    cands = sl._morpho_loan_leg_candidates("WETH", set())
    assert [b for b, _, _ in cands] == [borrower]
    assert 1.005 < cands[0][2] < 1.02


def test_ceiling_is_configurable(market, monkeypatch):
    from workers import sniper_loop as sl

    borrower = _addr(0xCF16)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=20.0)
    monkeypatch.setattr(sl, "_MORPHO_LOAN_LEG_WAKE_HF", 1.5)

    assert [b for b, _, _ in sl._morpho_loan_leg_candidates("WETH", set())] == [borrower]


def test_missing_record_or_unpriceable_is_fail_closed(market, monkeypatch):
    """Гейт на `hf_oracle is None` не стреляет — отбор обязан вести себя так же."""
    from workers.sniper_loop import _morpho_loan_leg_candidates

    borrower = _addr(0xFA11)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.0)
    market.prices["WETH"] = 2900.0

    _mrec.remove(borrower)
    assert _morpho_loan_leg_candidates("WETH", set()) == [], "нет записи → не поднимаем"

    _mrec.put(borrower, _record("cbBTC", "WETH", 1.0, 28.0))
    monkeypatch.setattr("workers.morpho_gate._engine_price_fn", lambda s: None)
    assert _morpho_loan_leg_candidates("WETH", set()) == [], "нет цены → не поднимаем"


# ── 3. слияние обеих ног ─────────────────────────────────────────────────────────
def test_both_legs_merged_and_sorted_by_urgency(market):
    """Коллатеральная ветка не тронута, долговая добавлена сверху, порядок — общий
    ключ срочности (граница первой, зомби в хвост)."""
    from workers.sniper_loop import _morpho_candidates_for_asset, _morpho_loan_leg_count

    # коллатеральные: тик по WETH, у них WETH — КОЛЛАТЕРАЛЬ
    boundary = _addr(0xB0)
    zombie = _addr(0x20)
    _mwl.add_position("WETH", boundary, _pos("WETH", "USDC", 2725.0))   # hf ≈ 0.9988
    _mwl.add_position("WETH", zombie, _pos("WETH", "USDC", 6000.0))     # hf ≈ 0.4536
    # долговая: WETH — ЗАЁМ на рынке cbBTC/WETH
    loan_leg = _addr(0xCB)
    market.publish(loan_leg, coll_tokens=1.0, borrow_tokens=28.6)       # hf ≈ 0.9974

    try:
        cands = _morpho_candidates_for_asset("WETH", 2721.8)
        order = [b for b, _, _ in cands]

        assert set(order) == {boundary, zombie, loan_leg}
        assert order[0] == boundary, "ближайший к границе — первым"
        assert order[1] == loan_leg
        assert order[-1] == zombie, "зомби — в хвост"
        assert _morpho_loan_leg_count("WETH", cands) == 1
    finally:
        _mwl.remove_position("WETH", boundary)
        _mwl.remove_position("WETH", zombie)


def test_no_loan_leg_leaves_collateral_ranking_byte_identical(market):
    """Регрессия: пока долговой ноги нет, поведение обязано быть прежним."""
    from workers.sniper_loop import _morpho_candidates_for_asset, _rank_morpho_candidates

    b1, b2 = _addr(0xA1), _addr(0xA2)
    _mwl.add_position("WETH", b1, _pos("WETH", "USDC", 2725.0))
    _mwl.add_position("WETH", b2, _pos("WETH", "USDC", 6000.0))
    try:
        merged = _morpho_candidates_for_asset("WETH", 2721.8)
        plain = _rank_morpho_candidates(_mwl.get_positions("WETH"), 2721.8)
        assert [(b, hf) for b, _, hf in merged] == [(b, hf) for b, _, hf in plain]
    finally:
        _mwl.remove_position("WETH", b1)
        _mwl.remove_position("WETH", b2)


# ── 4/5. preconf-полоса: та самая регрессия ──────────────────────────────────────
def test_preconf_lane_fires_on_loan_leg_with_empty_collateral_bucket(market, monkeypatch,
                                                                    capsys):
    """🔴 Ядро фикса. `_mwl.get_positions("WETH")` пуст — до фикса здесь был `continue`,
    и preconf-фора на рынке cbBTC/WETH терялась целиком, на каждом transmit'е ETH/USD."""
    import workers.sniper_oracle as so

    borrower = _addr(0x9E21)
    market.publish(borrower, coll_tokens=1.0, borrow_tokens=28.6)
    assert _mwl.get_positions("WETH") == {}, "коллатерального бакета WETH нет — это и есть суть"

    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price",
                        lambda a: 2900.0 if a == "WETH" else None)
    market.prices["WETH"] = 2900.0

    seen: list = []

    class _Ad:
        async def try_execute(self, b, p, coll, debt, price, hf, *a, **kw):
            seen.append({"borrower": b, "coll": coll, "debt": debt, "hf": hf})
            return False

    monkeypatch.setattr("core.adapters.registry.get_adapter_for", lambda p: _Ad())
    monkeypatch.setattr("workers.sniper_loop._pick_protocol_lane", lambda p, i: _OPERATOR)

    aggr = SimpleNamespace(max_tx_per_tick=3, min_profit=0.0, drift_max=0.0)
    asyncio.run(so._morpho_preconf_fire(["WETH"], time.time(), None, CONTRACT, aggr))

    assert len(seen) == 1, "кандидат долговой ноги обязан дойти до гейта"
    got = seen[0]
    assert got["borrower"] == borrower
    # 5: в гейт уходит коллатераль ПОЗИЦИИ, а не тикнувший актив
    assert got["coll"] == "cbBTC", "подставлять символ займа как коллатераль нельзя"
    assert got["debt"] == "WETH"
    assert got["hf"] == pytest.approx((1.0 * 84732.0 * 0.92) / (28.6 * 2900.0))
    assert "loan_leg=1" in capsys.readouterr().out


def test_preconf_lane_still_silent_when_nothing_matches(market, capsys):
    import workers.sniper_oracle as so

    aggr = SimpleNamespace(max_tx_per_tick=3, min_profit=0.0, drift_max=0.0)
    assert asyncio.run(
        so._morpho_preconf_fire(["NOSUCH"], time.time(), None, CONTRACT, aggr)) == 0
    assert "phase1_armed morpho" not in capsys.readouterr().out
