"""
SVR-разлок как триггер Morpho — правки 2026-09-01
(разбор `docs/fixes/2026-08-31_PROLIV_CBXRP_CONFIRM_BLOCKS_PRECONF.md` §14).

**Что выяснилось.** Весь USD-периметр Morpho на Base читает Chainlink `DualAggregator`
(SVR): новая цена НЕ существует для обычного читателя — ни на `latest`, ни на `pending` —
пока Atlas не оплатит разлок (`SecondaryRoundIdUpdated`) или не пройдёт cutoff.
Замеры: transmit без разлока → цена применилась через 6 блоков ≈ 12 с (cutoff 10 с);
transmit в N + разлок в N+1 → цена сменилась ровно в N+1. 14 из 14 Atlas-транзакций той
ночи содержали разлок внутри себя, 0 из 18 чужих.

**Следствия, которые здесь проверяются.**
1. Сегмент Atlas недостижим и пуст (91.3% премии уходит бидом) → ratio-коррекция
   вердикта по preconf-цене (F1-b) на таком фиде отправляет транзакцию в гарантированный
   `position is healthy`. Дефолт обязан быть ВЫКЛЮЧЕН.
2. Доступен сегмент ПОСЛЕ разлока/cutoff — момент, когда цена становится читаемой для
   всех, кто Atlas'у не платит. Значит разлок должен будить Morpho.
3. `DUAL_AGGREGATOR_ASSETS` был арбитрумовским ({WETH,WBTC,LINK,ARB,AAVE}) → на Base
   совпадал только WETH/AAVE, и подписка шла на ОДИН агрегатор из семи.
"""

from __future__ import annotations

import config
import workers.svr_apply_scheduler as sch


# ── (1) F1-b обязан быть выключен на SVR-периметре ────────────────────────────────
def test_preconf_ratio_is_off_by_default():
    """На DualAggregator ratio-коррекция может только произвести реверт: она повышает
    вердикт по цене, которой в оракуле рынка ещё нет."""
    assert config.MORPHO_CONFIRM_PRECONF_RATIO is False


def test_preconf_pending_confirm_stays_on():
    """F1 (confirm на `pending`) безопасен — он ЧИТАЕТ оракул, а не предсказывает его.
    На SVR-фиде просто не сработает, но останется полезен, если появится не-SVR."""
    assert config.MORPHO_CONFIRM_PRECONF is True


# ── (2) Набор SVR-активов пересобран под Base ─────────────────────────────────────
def test_dual_aggregator_set_covers_the_base_perimeter():
    """Замер `typeAndVersion()`: все восемь резолвящихся USD-фидов периметра —
    `DualAggregator 1.0.0`. Отсутствие символа здесь = невидимый нам разлок."""
    for sym in ("cbXRP", "cbADA", "cbDOGE", "cbBTC", "tBTC", "SOL", "WETH", "AAVE"):
        assert sym in config.DUAL_AGGREGATOR_ASSETS, sym
        assert sym in config.CHAINLINK_FEEDS, f"{sym} без фида — бутстрап его отбросит"


def test_default_cutoff_matches_the_base_measurement():
    """На Base было ЗАМЕРЕНО 10 с (до 04.11.2026); CUT30: ≈04.11 19–20 UTC Chainlink поднял cutoff Dual до
    30 с — по цепи apply T+16 (WETH, cbHYPE, cbZEC). Дефолт 10 будил гейт на 20 с раньше цены."""
    assert config.SVR_DEFAULT_CUTOFF_SEC == 30.0
    assert sch._DEFAULT_CUTOFF_SEC == 30.0


def test_cutoff_lookback_is_bounded():
    """9M блоков бесплатная нода отклоняет; на Base CutoffTimeSet не эмитился ни разу."""
    assert 0 < config.SVR_CUTOFF_LOOKBACK_BLOCKS <= 1_000_000


# ── (3) Пробуждение Morpho на разлоке ─────────────────────────────────────────────
class _Spy:
    def __init__(self, monkeypatch):
        self.oracle_events: list = []
        self.updates: list = []
        monkeypatch.setattr(sch, "notify_oracle_event", self.oracle_events.append)
        monkeypatch.setattr(sch, "notify_update", self.updates.append)
        monkeypatch.setattr(sch, "_MORPHO_ACTIVE", True, raising=False)
        monkeypatch.setattr(config, "SVR_MORPHO_WAKE", True, raising=False)
        sch._morpho_woken.clear()


def test_unlock_wakes_both_the_fast_lane_and_the_scan_loop(monkeypatch):
    spy = _Spy(monkeypatch)
    sch._wake_morpho("cbXRP", 42, "unlock")
    assert spy.oracle_events == ["cbXRP"]
    assert spy.updates == ["cbXRP"]
    assert sch._stats["morpho_wakes"] >= 1


def test_wake_is_deduped_per_round(monkeypatch):
    """WS-путь и getLogs-путь видят ОДИН разлок, а cutoff-ветка может совпасть с ним —
    будить трижды незачем."""
    spy = _Spy(monkeypatch)
    sch._wake_morpho("cbADA", 7, "unlock-ws")
    sch._wake_morpho("cbADA", 7, "unlock")
    sch._wake_morpho("cbADA", 7, "cutoff")
    assert spy.oracle_events == ["cbADA"]
    # следующий раунд — снова будим
    sch._wake_morpho("cbADA", 8, "unlock")
    assert spy.oracle_events == ["cbADA", "cbADA"]


def test_shared_aggregator_wakes_every_sibling(monkeypatch):
    """cbBTC и tBTC читают ОДИН агрегатор (0xe5ec87a3). Словарь agg→asset оставил бы
    из них одного, и разлок будил бы только его — рынки второго остались бы спящими."""
    spy = _Spy(monkeypatch)
    monkeypatch.setattr(sch, "_agg_siblings", {"0xe5ec87a394": ["cbBTC", "tBTC"]},
                        raising=False)
    sch._wake_morpho("tBTC", 1, "unlock")
    assert sorted(spy.oracle_events) == ["cbBTC", "tBTC"]
    assert sorted(spy.updates) == ["cbBTC", "tBTC"]


def test_siblings_fallback_to_the_asset_itself(monkeypatch):
    monkeypatch.setattr(sch, "_agg_siblings", {}, raising=False)
    assert sch._siblings_of("cbXRP") == ["cbXRP"]


def test_no_wake_when_morpho_is_disabled(monkeypatch):
    spy = _Spy(monkeypatch)
    monkeypatch.setattr(sch, "_MORPHO_ACTIVE", False, raising=False)
    sch._wake_morpho("cbXRP", 1, "unlock")
    assert spy.oracle_events == []


def test_no_wake_when_flag_is_off(monkeypatch):
    spy = _Spy(monkeypatch)
    monkeypatch.setattr(config, "SVR_MORPHO_WAKE", False, raising=False)
    sch._wake_morpho("cbXRP", 1, "unlock")
    assert spy.oracle_events == []


def test_wake_never_raises_into_the_scheduler(monkeypatch):
    """Телеметрия/побудка не имеют права уронить SVR-цикл — он единственный источник
    сигнала о разлоке."""
    spy = _Spy(monkeypatch)

    def _boom(_sym):
        raise RuntimeError("hot loop not registered")

    monkeypatch.setattr(sch, "notify_oracle_event", _boom)
    sch._wake_morpho("cbXRP", 1, "unlock")   # не должно бросить


# ── (4) Бутстрап обязан собрать ВЕСЬ набор, а не первый удавшийся фид ─────────────
def test_bootstrap_reports_hard_skips_separately(monkeypatch):
    """Живой случай 2026-09-01: 429 от base.org на старте → из восьми фидов разрешился
    один SOL, и цикл вышел по `if agg_to_asset` как «успех». Подписка на разлоки шести
    рынков из семи была бы молча потеряна. Различать «нет фида/не Dual» (окончательно)
    и «RPC отвалился» (повторить) — обязательное условие ретрая."""
    class _FailW3:
        class eth:
            @staticmethod
            def contract(*a, **k):
                raise RuntimeError("429 Too Many Requests")
    a2a, tok, cut, cs, hard = sch._bootstrap(_FailW3())
    # ARB/LINK/WBTC — нет токена/фида на Base → окончательный отказ
    assert {"ARB", "LINK", "WBTC"} <= hard
    # cbXRP упал по RPC — он НЕ в hard_skip, его надо повторить
    assert "cbXRP" not in hard
    assert tok == {}


def test_bootstrap_skips_already_resolved(monkeypatch):
    """Повторная попытка не должна заново дёргать то, что уже разрешено."""
    seen: list = []

    class _W3:
        class eth:
            @staticmethod
            def contract(address=None, abi=None):
                seen.append(address)
                raise RuntimeError("boom")

    sch._bootstrap(_W3(), skip={"cbXRP", "cbADA", "cbDOGE", "cbBTC", "tBTC", "SOL",
                                "WETH", "AAVE"})
    assert seen == []


def test_typeandversion_rpc_failure_is_not_a_verdict():
    """🔴 Прод 2026-09-01: `skip cbXRP: not DualAggregator ('')` — обычный 429 на
    `typeAndVersion()` глушился `except: pass`, оставлял tv="" и объявлял фид не-Dual
    НАВСЕГДА. Так была бы тихо потеряна подписка на разлоки самого доходного рынка ночи.
    Провал вызова обязан вести к повтору, а не к приговору."""
    class _Fn:
        def __init__(self, v): self._v = v
        def call(self):
            if self._v is None:
                raise RuntimeError("429 Too Many Requests")
            return self._v

    class _Contract:
        def __init__(self, agg, tv):
            self.functions = type("F", (), {
                "aggregator": lambda s=None, a=agg: _Fn(a),
                "typeAndVersion": lambda s=None, t=tv: _Fn(t),
            })()

    class _Eth:
        block_number = 1000
        def contract(self, address=None, abi=None):
            # прокси отдаёт агрегатор, агрегатор роняет typeAndVersion
            return _Contract("0x" + "ab" * 20, None)
        def get_logs(self, *a, **k): return []

    class _W3:
        eth = _Eth()
        @staticmethod
        def to_checksum_address(a): return a

    a2a, tok, cut, aggs, hard = sch._bootstrap(_W3())
    assert "cbXRP" not in hard, "падение typeAndVersion не должно быть приговором фиду"
    assert "cbXRP" not in tok
