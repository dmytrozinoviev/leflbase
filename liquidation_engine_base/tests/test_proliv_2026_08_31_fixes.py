"""
Фиксы F1–F6 из разбора пролива 30/31.08
(`docs/fixes/2026-08-31_PROLIV_CBXRP_CONFIRM_BLOCKS_PRECONF.md`).

Ночь дала 71 ликвидацию Morpho на Base на $5 120 премии; мы взяли 0. Из $5 103 адресуемой
премии $4 903 (49 позиций) движок УВИДЕЛ, довёл до гейта и сам же отсёк на ончейн-confirm'е,
потому что confirm читал состояние БЕЗ block-параметра, т.е. `latest`, где цена ещё старая.
Дельта `hf_onchain − hf_model` внутри рынка была КОНСТАНТНОЙ (+0.0053) — разница ровно в
одном числе, цене оракула, а не ошибка в формуле HF.

Здесь проверяется каждое из шести исправлений:
  F1 — confirm умеет выносить вердикт на preconf-состоянии (block_tag="pending");
  F2 — «ончейн-цена ещё старая» уводит кандидата в armed-очередь, а не выбрасывает;
  F3 — кандидаты каскада ранжируются по срочности и обходятся пачками, не по одному;
  F4 — быстрый preconf-путь видит ИЗОЛИРОВАННЫЙ morpho_watchlist;
  F5 — цепочка confirm'а переопределяется выделенным контуром из env;
  F6 — позиция с вырожденным liq_price не попадает в вотчлист.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from eth_account import Account

import config
from cache import morpho_record_cache as _mrec
from cache.price_cache import update_price
import workers.morpho_gate as mg
from workers import morpho_armed as _armed

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
LLTV_86 = 860000000000000000
ORACLE_PRICE_3000 = 3 * 10 ** 27

_OPERATOR = Account.from_key("0x" + "11" * 32)


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


def _record() -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "collateral_tokens": 1.0, "base_debt_tokens": 2600.0,
        "lltv": 0.86, "debt_usd": 2600.0, "liq_bonus": 0.13,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        "oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
        "borrow_raw": 2600 * 10 ** 6, "collateral_usd": 3000.0,
        "market_id": "d4a903dc6d" + "0" * 54,
    }


def _pos() -> SimpleNamespace:
    now = time.time()
    return SimpleNamespace(liq_price=3020.0, liq_price_updated_at=now,
                           onchain_hf=0.0, onchain_hf_at=0.0, debt_symbol="USDC")


class _TagAwareConfirm:
    """Один и тот же заёмщик, ДВА разных состояния: `latest` (цена ещё старая, позиция
    здорова) и `pending` (transmit приземлился во флешблок, позиция ликвидируема). Ровно
    та синтетика, которую требует F1."""

    def __init__(self, *, latest_hf: float, pending_hf: float):
        self.latest_hf, self.pending_hf = latest_hf, pending_hf
        self.seen: list = []

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.seen.append(block_tag)
        hf = self.pending_hf if block_tag == "pending" else self.latest_hf
        state = {"oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
                 "borrow_raw": 2600 * 10 ** 6, "borrow_shares": 2600 * 10 ** 6, "hf": hf}
        return (hf < 1.0, ORACLE_PRICE_3000, state)


@pytest.fixture
def adapter():
    from core.adapters.morpho_adapter import MorphoAdapter
    return MorphoAdapter(contract_address=CONTRACT)


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    update_price("WETH", 3000.0)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    monkeypatch.setattr(mg, "is_executing", lambda b: False)
    monkeypatch.setattr(mg, "try_claim", lambda b: True)
    monkeypatch.setattr(mg, "clear_execution", lambda b: None)
    monkeypatch.setattr(mg, "_get_cooldowns", lambda: {})
    monkeypatch.setattr(mg._op_pool, "allocate_nonce_for", lambda op: 0)
    monkeypatch.setattr(mg._op_pool, "reset_nonce_for", lambda op, n: None)
    monkeypatch.setattr("cache.gas_cache.get_fire_gas_price_wei", lambda m: 100_000_000)
    _armed.reset()
    yield
    _armed.reset()
    for b in _mrec.all_borrowers():
        _mrec.remove(b)


def _run(adapter, borrower, pos=None, **kw):
    return asyncio.run(mg.try_execute_morpho(
        adapter, borrower, pos or _pos(), "WETH", "USDC", 3000.0, 0.99,
        time.time(), None, CONTRACT, 0.0, 0.0, operator=_OPERATOR, **kw,
    ))


# ── F1 — confirm на preconf-состоянии ─────────────────────────────────────────────
def test_f1_preconf_state_fires_where_latest_would_block(adapter, monkeypatch, capsys):
    """`latest` = HF 1.003 (здорова), preconf-`pending` = HF 0.996 → ДОЛЖНЫ выстрелить.
    До фикса эта ветка отсекала 49 позиций на $4 903 за одну ночь.

    🔴 РЕВИЗИЯ H2-1(b), 2026-09-15. Исходная редакция теста стреляла по ОДНОМУ
    preconf-эндпоинту на паре WETH/USDC, то есть на SVR-фиде. На DualAggregator'е такой
    вердикт не авторитетен (см. ниже), поэтому пара здесь заменена на не-SVR: смысл F1 —
    «умеем судить по preconf-состоянию» — сохраняется в чистом виде, а SVR-случай
    проверяется отдельными тестами."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset(), raising=False)
    monkeypatch.setattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset(), raising=False)
    fetcher = _TagAwareConfirm(latest_hf=1.003, pending_hf=0.996)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", fetcher, "pending")])
    borrower = _addr(0x0F1A)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is True
    assert fetcher.seen == ["pending"], "вердикт обязан выноситься на preconf-состоянии"
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_h2_preconf_alone_does_not_fire_on_svr_pair(adapter, monkeypatch, capsys):
    """H2-1(b): на SVR-паре «ликвидируема» с тега `pending` — не вердикт, а заявка.

    Лог 15.09, 14:47:21-24 по `0x2289A5C8`: шесть эндпоинтов из семи сказали «здорова»
    (hf_onchain=1.0009, ончейн-реплей это подтвердил), `preconf3@pending` сказал
    «ликвидируема» — цепочка вернулась по первому решённому вердикту, и мы выстрелили
    по одному оптимистичному узлу. Подтвердить некем → не стреляем."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"WETH"}), raising=False)
    fetcher = _TagAwareConfirm(latest_hf=1.003, pending_hf=0.996)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", fetcher, "pending")])
    borrower = _addr(0x0F1E)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "[DRY_RUN] FIRE morpho" not in capsys.readouterr().out


def test_h2_sealed_endpoint_overrules_preconf_on_svr_pair(adapter, monkeypatch, capsys):
    """H2-1(b): запечатанное состояние отменяет оптимизм preconf'а — и говорит об этом.

    Ровно случай 15.09: preconf=«ликвидируема», sealed=«здорова» → файра нет, а в логе
    остаётся строка расхождения (без неё разбор снова пришлось бы делать ончейн-сканом)."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"WETH"}), raising=False)
    pre = _TagAwareConfirm(latest_hf=1.003, pending_hf=0.996)
    sealed = _TagAwareConfirm(latest_hf=1.003, pending_hf=1.003)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", pre, "pending"), ("sealed", sealed, None)])
    borrower = _addr(0x0F1F)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    out = capsys.readouterr().out
    assert "SVR pending-вердикт отклонён запечатанным" in out
    assert "[DRY_RUN] FIRE morpho" not in out


def test_h2_sealed_confirmation_restores_the_fire(adapter, monkeypatch, capsys):
    """H2-1(b) не запирает дверь: как только запечатанное состояние ПОДТВЕРЖДАЕТ preconf,
    выстрел происходит. Это и есть честная гонка в apply-блоке, ради которой всё делалось."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"WETH"}), raising=False)
    pre = _TagAwareConfirm(latest_hf=0.996, pending_hf=0.996)
    sealed = _TagAwareConfirm(latest_hf=0.996, pending_hf=0.996)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", pre, "pending"), ("sealed", sealed, None)])
    borrower = _addr(0x0F20)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is True
    assert sealed.seen == [None], "подтверждать обязано ЗАПЕЧАТАННОЕ состояние"
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_f1_preconf_healthy_still_blocks(adapter, monkeypatch, capsys):
    """Обратный случай: preconf вернул HF>1 → НЕ стреляем. Fail-closed не ослаблен —
    preconf-состояние авторитетно в обе стороны, а не только «в пользу выстрела»."""
    fetcher = _TagAwareConfirm(latest_hf=0.99, pending_hf=1.004)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", fetcher, "pending")])
    borrower = _addr(0x0F1B)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "[DRY_RUN] FIRE morpho" not in capsys.readouterr().out


def test_f1_undecidable_preconf_falls_through_to_latest(adapter, monkeypatch):
    """Preconf не ответил (None) → цепочка идёт дальше на `latest`. Fail-closed остаётся
    fail-closed: «не смогли прочитать» ≠ «стреляем»."""
    class _Dead:
        def confirm_liquidatable(self, borrower, record, block_tag=None):
            return (None, None, None)

    fetcher = _TagAwareConfirm(latest_hf=0.99, pending_hf=0.99)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Dead(), "pending"), ("latest", fetcher, None)])
    borrower = _addr(0x0F1C)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is True
    assert fetcher.seen == [None]


def test_f1_confirm_source_is_reported(adapter, monkeypatch, capsys):
    """Телеметрия F1: источник вердикта виден в логе скипа (`src=`) и в счётчиках —
    иначе после деплоя нечем отличить «preconf работает» от «preconf молча отвалился»."""
    fetcher = _TagAwareConfirm(latest_hf=1.5, pending_hf=1.5)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", fetcher, "pending")])
    borrower = _addr(0x0F1D)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "src=preconf@pending" in capsys.readouterr().out
    assert mg.get_confirm_source_stats().get("preconf@pending", 0) >= 1


def test_f1_default_chain_puts_preconf_first():
    """Порядок цепочки — не «платный первым», а «то состояние, против которого исполнится
    наша транзакция, первым». Проверяем на реальном построителе цепочки."""
    mg._confirm_fetchers = []
    try:
        chain = mg._get_confirm_fetchers()
        assert chain, "цепочка confirm'а пуста"
        assert chain[0][2] == "pending"
        assert chain[0][0] == "preconf"
    finally:
        mg._confirm_fetchers = []


# ── F5 — выделенный контур под confirm ────────────────────────────────────────────
def test_f5_confirm_rpc_override_parsing():
    parsed = mg._parse_confirm_override("paid=https://a.example,https://b.example, ,junk")
    assert parsed == [("paid", "https://a.example"), ("confirm", "https://b.example")]
    assert mg._parse_confirm_override("") == []


def test_f5_override_lands_in_the_chain_right_after_preconf(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RPC_URLS",
                        "dedicated=https://confirm.example", raising=False)
    mg._confirm_fetchers = []
    try:
        chain = mg._get_confirm_fetchers()
        names = [n for n, _, _ in chain]
        assert names[0] == "preconf"
        # G1 (2026-09-03): preconf-голов может быть несколько; выделенный F5-контур
        # обязан идти сразу ЗА ними, но перед общими бесплатными узлами.
        _tags = [t for _n, _f, t in chain]
        _first_regular = _tags.index(None)
        assert names[_first_regular] == "dedicated"
        assert set(names[:_first_regular]) <= {"preconf", "preconf2", "preconf3"}
    finally:
        mg._confirm_fetchers = []


# ── F2 — armed-очередь вместо одноразового скипа ──────────────────────────────────
def test_f2_arms_when_only_the_price_has_not_landed(adapter, monkeypatch, capsys):
    """Модель ниже порога, ончейн HF=1.0053 (та самая замеренная дельта), по активу висит
    preconf-пендинг → кандидат уходит в armed-очередь, а не в мусор."""
    fetcher = _TagAwareConfirm(latest_hf=1.0053, pending_hf=1.0053)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    monkeypatch.setattr("cache.price_cache.is_oracle_pending", lambda a: True)
    borrower = _addr(0x0F2A)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "ARMED" in capsys.readouterr().out
    assert _armed.count() == 1


def test_f2_does_not_arm_a_genuinely_healthy_position(adapter, monkeypatch):
    """HF=1.5 — это здоровье, а не лаг цены. Взводить нечего."""
    fetcher = _TagAwareConfirm(latest_hf=1.5, pending_hf=1.5)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    monkeypatch.setattr("cache.price_cache.is_oracle_pending", lambda a: True)
    borrower = _addr(0x0F2B)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert _armed.count() == 0


def test_f2_does_not_arm_without_a_pending_transmit(adapter, monkeypatch):
    """Нет preconf-пендинга по активу — значит расхождение не объясняется «цена в пути»."""
    fetcher = _TagAwareConfirm(latest_hf=1.0053, pending_hf=1.0053)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    monkeypatch.setattr("cache.price_cache.is_oracle_pending", lambda a: False)
    borrower = _addr(0x0F2C)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert _armed.count() == 0


def test_f2_rpc_error_does_not_arm(adapter, monkeypatch):
    """`None` — это слепота, а не гонка. Fail-closed лечится RPC-контуром (F5), не очередью."""
    class _Dead:
        def confirm_liquidatable(self, borrower, record, block_tag=None):
            return (None, None, None)

    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("dead", _Dead(), None)])
    monkeypatch.setattr("cache.price_cache.is_oracle_pending", lambda a: True)
    borrower = _addr(0x0F2D)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert _armed.count() == 0


def test_f2_recheck_from_armed_does_not_rearm(adapter, monkeypatch):
    """Перепроверка не продлевает дедлайн: иначе кандидат, которому каждый раз отвечают
    «ещё старая», жил бы в очереди вечно."""
    fetcher = _TagAwareConfirm(latest_hf=1.0053, pending_hf=1.0053)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    monkeypatch.setattr("cache.price_cache.is_oracle_pending", lambda a: True)
    borrower = _addr(0x0F2E)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower, from_armed=True) is False
    assert _armed.count() == 0


def test_f2_queue_expires_and_is_capped(monkeypatch):
    now = time.time()
    assert _armed.arm("0xaa", "WETH", _pos(), 0.99, now=now) is True
    # повторное взведение не создаёт второй записи и не двигает дедлайн
    assert _armed.arm("0xaa", "WETH", _pos(), 0.99, now=now + 1.0) is True
    assert _armed.count() == 1
    assert _armed.due(now=now + 0.1)
    assert _armed.due(now=now + 999.0) == []
    assert _armed.count() == 0
    assert _armed.stats()["expired"] == 1

    monkeypatch.setattr(config, "MORPHO_ARMED_MAX", 2, raising=False)
    monkeypatch.setattr(_armed, "_MAX", 2, raising=False)
    assert _armed.arm("0x01", "WETH", _pos(), 0.99) is True
    assert _armed.arm("0x02", "WETH", _pos(), 0.99) is True
    assert _armed.arm("0x03", "WETH", _pos(), 0.99) is False


def test_f2_fire_disarms():
    _armed.arm("0xbb", "WETH", _pos(), 0.99)
    _armed.disarm("0xbb", fired=True)
    assert _armed.count() == 0
    assert _armed.stats()["fired"] == 1


# ── F3 — ранжирование кандидатов каскада ──────────────────────────────────────────
def test_f3_candidates_ranked_boundary_first_zombies_last():
    """Кап (max_tx) съедается ПЕРВЫМИ проверенными. Если первыми идут зомби с hf≈0,
    позиции у самой границы — те, за которые идёт гонка — до гейта не доходят."""
    from workers.sniper_loop import _rank_morpho_candidates

    def _p(liq: float):
        return SimpleNamespace(liq_price=liq, debt_symbol="USDC")

    positions = {
        "0xzombie":   _p(1e20),      # hf ≈ 0 — вырожденная, в хвост
        "0xdeep":     _p(6000.0),    # hf = 0.5 — глубоко подводная, тоже в хвост
        "0xboundary": _p(3005.0),    # hf ≈ 0.9983 — вот за неё и гонка
        "0xhealthy":  _p(2000.0),    # hf = 1.5
        "0xbad":      _p(0.0),       # невалидна — выбрасывается
    }
    ranked = _rank_morpho_candidates(positions, 3000.0)
    order = [b for b, _, _ in ranked]
    assert "0xbad" not in order
    assert order[0] == "0xboundary"
    assert order[-2:] == ["0xdeep", "0xzombie"] or order[-2:] == ["0xzombie", "0xdeep"]
    assert order.index("0xboundary") < order.index("0xzombie")


# ── F4 — быстрый preconf-путь видит morpho_watchlist ──────────────────────────────
def test_f4_preconf_fast_lane_uses_morpho_watchlist_and_preconf_price(monkeypatch, capsys):
    """За ночь 30/31.08 было 303 события `oracle_preconf` → 303 × `phase1 no_candidates`:
    phase1 читал общий Aave-индекс и требовал presign-кэш, который наполняет воркер,
    не запускаемый при выключенном Aave. Своя ветка должна взять кандидатов из
    ИЗОЛИРОВАННОГО morpho_watchlist и считать HF по PRECONF-цене."""
    import workers.sniper_oracle as so
    from cache import morpho_watchlist as _mwl

    borrower = _addr(0x0F4A)
    pos = SimpleNamespace(liq_price=3020.0, debt_symbol="USDC",
                          liq_price_updated_at=time.time(),
                          onchain_hf=0.0, onchain_hf_at=0.0)
    _mwl.add_position("WETH", borrower, pos)
    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price",
                        lambda a: 2900.0 if a == "WETH" else None)

    seen: list = []

    class _Ad:
        async def try_execute(self, b, p, coll, debt, price, hf, *a, **kw):
            seen.append((b, price, hf))
            return False

    monkeypatch.setattr("core.adapters.registry.get_adapter_for", lambda p: _Ad())
    monkeypatch.setattr("workers.sniper_loop._pick_protocol_lane", lambda p, i: _OPERATOR)

    aggr = SimpleNamespace(max_tx_per_tick=3, min_profit=0.0, drift_max=0.0)
    fired = asyncio.run(so._morpho_preconf_fire(["WETH"], time.time(), None, CONTRACT, aggr))

    try:
        assert fired == 0
        assert len(seen) == 1
        _b, _price, _hf = seen[0]
        assert _b == borrower
        assert _price == 2900.0, "HF обязан считаться по preconf-цене, иначе фора теряется"
        assert abs(_hf - 2900.0 / 3020.0) < 1e-9
        assert "phase1_armed morpho WETH candidates=1" in capsys.readouterr().out
    finally:
        _mwl.remove_position("WETH", borrower)


def test_f4_no_positions_is_a_silent_noop(monkeypatch, capsys):
    import workers.sniper_oracle as so
    aggr = SimpleNamespace(max_tx_per_tick=3, min_profit=0.0, drift_max=0.0)
    assert asyncio.run(
        so._morpho_preconf_fire(["NOSUCH"], time.time(), None, CONTRACT, aggr)) == 0
    assert "phase1_armed morpho" not in capsys.readouterr().out


# ── F6 — вырожденный liq_price не попадает в вотчлист ─────────────────────────────
def test_f6_dust_collateral_position_is_not_watchlisted(capsys):
    """0xE34193…32E0 (weETH/WETH): liq_price = 2.34e20, hf ≈ 0 → 2 370 из 2 412 скипов
    `low_profit_snapshot` за ночь от ОДНОГО заёмщика."""
    import workers.morpho_scan_worker as msw
    msw._insane_seen.discard("0xE34193154701AB8cAa7786FE728168a6970032E0")
    assert msw._sane_for_watchlist(
        1.8e-17, 2.336916714544e20,
        "0xE34193154701AB8cAa7786FE728168a6970032E0", "weETH", "WETH") is False
    assert "insane_liq_price" in capsys.readouterr().out


def test_f6_healthy_and_deeply_underwater_positions_survive():
    """Порог не должен трогать ни здоровые, ни просто глубоко подводные позиции —
    иначе мы выключим себе реальный рынок вместо мусора."""
    import workers.morpho_scan_worker as msw
    for hf, liq in ((1.19, 2520.0), (0.98, 3061.0), (0.51, 5882.0), (0.001, 3.0e6)):
        assert msw._sane_for_watchlist(hf, liq, _addr(hf.__hash__() & 0xffff),
                                       "WETH", "USDC") is True


def test_f6_nan_and_inf_are_rejected():
    import workers.morpho_scan_worker as msw
    assert msw._sane_for_watchlist(float("nan"), 1.0, _addr(1), "WETH", "USDC") is False
    assert msw._sane_for_watchlist(1.0, float("inf"), _addr(2), "WETH", "USDC") is False


# ── F1/F4 — модель считает по preconf-цене ────────────────────────────────────────
def test_model_hf_prefers_the_preconf_price(monkeypatch):
    """Иначе связка чинится наполовину: confirm судит по флешблоку, а триггер — по
    запечатанному блоку, и кандидат до гейта не доходит вообще."""
    update_price("WETH", 3000.0)
    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price",
                        lambda a: 2750.0 if a == "WETH" else None)
    assert mg._engine_price_fn("WETH") == 2750.0
    assert mg._engine_price_fn("USDC") == 1.0          # стейбл всегда $1
    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price", lambda a: None)
    assert mg._engine_price_fn("WETH") == 3000.0       # пендинга нет → прежний путь


# ── F1-b — ratio-коррекция вердикта по preconf-цене ───────────────────────────────
# Замеры 2026-09-01 с Virginia закрыли оба очевидных обходных пути:
#   • Alchemy `pending` НЕ флешблочный — отстаёт от `latest` (50725351 против 50725353);
#   • бесплатный preconf-эндпоинт отдаёт `over rate limit` (-32016), его насыщает наш же
#     flashblocks_feed → preconf-звено цепочки пропускает не всегда.
# Поэтому нужен второй путь: авторитетные СУММЫ с `latest` + движение HF по отношению
# preconf-цены к запечатанной (transmit меняет ровно одно число — цену).
# 🔴 С 2026-09-01 F1-b ВЫКЛЮЧЕН по умолчанию: замеры показали, что весь USD-периметр Base
# сидит на SVR DualAggregator, где цена не читается до разлока Atlas, и коррекция может
# только произвести реверт (§14 разбора). Механизм оставлен в коде на случай появления
# не-SVR фида, поэтому тесты ниже включают флаг ЯВНО — они проверяют его корректность,
# а не то, что он активен на этом деплое (это проверяет
# test_preconf_ratio_is_off_by_default в tests/test_svr_morpho_wake_2026_09_01.py).
def _prices(monkeypatch, pending: dict, sealed: dict):
    monkeypatch.setattr(mg, "_CONFIRM_PRECONF_RATIO", True, raising=False)
    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price",
                        lambda a: pending.get(a))
    monkeypatch.setattr(mg, "_get_oracle_price", lambda a: sealed.get(a))
    monkeypatch.setattr(mg, "_get_price", lambda a: sealed.get(a))


def test_f1b_ratio_is_bias_free_and_stable_safe(monkeypatch):
    """Обе цены — из одного источника, поэтому постоянное смещение USD-базиса против
    оракула рынка сокращается. Стейбл фиксирован на 1.0: Chainlink-фида для него нет."""
    _prices(monkeypatch, {"WETH": 2900.0}, {"WETH": 3000.0})
    r = mg.preconf_price_ratio("WETH", "USDC")
    assert abs(r - 2900.0 / 3000.0) < 1e-12
    # обе ноги двигаются одинаково → курс не изменился → двигать нечего
    _prices(monkeypatch, {"WETH": 2900.0, "cbBTC": 96700.0},
            {"WETH": 3000.0, "cbBTC": 100034.48275862069})
    assert abs(mg.preconf_price_ratio("WETH", "cbBTC") - 1.0) < 1e-9
    # пендинга нет вообще → None
    _prices(monkeypatch, {}, {"WETH": 3000.0})
    assert mg.preconf_price_ratio("WETH", "USDC") is None
    # нечем нормировать (нет запечатанной цены) → None, а не «двигаем наугад»
    _prices(monkeypatch, {"WETH": 2900.0}, {})
    assert mg.preconf_price_ratio("WETH", "USDC") is None


def test_f1b_upgrades_healthy_verdict_when_price_is_in_flight(adapter, monkeypatch, capsys):
    """`latest` = 1.0053 (та самая замеренная дельта), preconf-цена ниже на 1% →
    вердикт становится True и мы стреляем."""
    fetcher = _TagAwareConfirm(latest_hf=1.0053, pending_hf=1.0053)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    _prices(monkeypatch, {"WETH": 2970.0}, {"WETH": 3000.0})   # ratio 0.99 → 0.9953
    borrower = _addr(0x0F1E)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is True
    out = capsys.readouterr().out
    assert "preconf_ratio" in out
    assert "[DRY_RUN] FIRE morpho" in out
    assert mg.get_confirm_source_stats().get("preconf_ratio", 0) >= 1


def test_f1b_does_not_upgrade_when_ratio_is_not_enough(adapter, monkeypatch, capsys):
    """Движение цены слишком мало, чтобы увести HF под единицу → остаёмся молчать
    (и уходим в armed-очередь, если пендинг висит)."""
    fetcher = _TagAwareConfirm(latest_hf=1.0053, pending_hf=1.0053)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    _prices(monkeypatch, {"WETH": 2999.0}, {"WETH": 3000.0})   # ratio 0.99967 → 1.0050
    borrower = _addr(0x0F1F)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "[DRY_RUN] FIRE morpho" not in capsys.readouterr().out


def test_f1b_never_downgrades_a_liquidatable_verdict(adapter, monkeypatch, capsys):
    """Коррекция умеет только False→True. Цена чуть отросла, ончейн говорит
    «ликвидируема» — стреляем, а не отменяем: авторитет остаётся за чтением цепочки."""
    fetcher = _TagAwareConfirm(latest_hf=0.995, pending_hf=0.995)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    _prices(monkeypatch, {"WETH": 3005.0}, {"WETH": 3000.0})   # ratio 1.0017
    borrower = _addr(0x0F20)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is True
    assert "preconf_ratio" not in capsys.readouterr().out


def test_f1b_does_not_touch_a_genuinely_healthy_position(adapter, monkeypatch, capsys):
    """HF=1.5 вне окрестности единицы — никакое движение цены на проценты его не
    перевернёт, и пытаться нельзя: это была бы стрельба по здоровой позиции."""
    fetcher = _TagAwareConfirm(latest_hf=1.5, pending_hf=1.5)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("latest", fetcher, None)])
    _prices(monkeypatch, {"WETH": 1500.0}, {"WETH": 3000.0})   # ratio 0.5
    borrower = _addr(0x0F21)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "preconf_ratio" not in capsys.readouterr().out


def test_f1b_preconf_leg_gets_its_own_shorter_timeout(monkeypatch):
    """Бесплатный preconf-узел лимитирован (замер: 52-61 мс когда пропускает, ~1950 мс
    или -32016 когда нет). Платить за его отказ полным бюджетом confirm'а нельзя."""
    assert mg._CONFIRM_PRECONF_TIMEOUT_S < mg._CONFIRM_TIMEOUT_S
    mg._confirm_fetchers = []
    try:
        chain = mg._get_confirm_fetchers()
        # G1 (2026-09-03): preconf-голов теперь несколько (RPC_FLASHBLOCKS_PRECONF_URLS),
        # поэтому «обычное» звено ищем по тегу, а не по индексу 1.
        pre_legs = [c for c in chain if c[2] == "pending"]
        oth_legs = [c for c in chain if c[2] != "pending"]
        assert pre_legs and oth_legs
        for _n, _f, _t in pre_legs:
            assert _f.w3.provider._request_kwargs["timeout"] == mg._CONFIRM_PRECONF_TIMEOUT_S
        assert oth_legs[0][1].w3.provider._request_kwargs["timeout"] == mg._CONFIRM_TIMEOUT_S
    finally:
        mg._confirm_fetchers = []
