"""
Фиксы разбора пролива 2026-08-28 (docs/fixes/2026-08-28_PROLIV_CBADA_MISS_AND_RPC_DEGRADATION.md).

Повод: свеча 16:00 UTC, четыре реальных ликвидации в рынке cbADA/USDC, из них одна наша по
всем фильтрам ($18 630 repaid, премия $2 361.57) — ушла к конкуренту, три отсеклись порогом
пыли. Сервис при этом не падал: упал ценовой контур и связность RPC.

  P1  периметр подписан на НАСТОЯЩИЕ Chainlink-фиды своих рынков (ADA/DOGE/XRP/SOL);
      DEX-спот демотирован в фолбэк, бюджет свежести следует за основным источником.
  P2  мёртвый base.lava.build (410 Gone) в карантине конфига; ценовой HTTP-поллер получил
      полноценный список эндпоинтов и ПЕРМАНЕНТНЫЙ бан на 410/402.
  P3  402/«Out of CU»/monthly-quota получают длинный кулдаун вместо 60с.
  P4  B1 монотонность pending-раунда + курсор по блоку в preconf-фиде;
      B2 fail-closed приём в скоупинг-карту; B3 поматочный эвикшен (в test_morpho_discovery);
      B4 частично — символы ВСЕХ at-risk рынков заёмщика будят его бакет.
  Режим верификации: пороги пыли опущены (взять любую ликвидацию, движок ещё не стрелял).
"""

from __future__ import annotations

import time

import pytest

import config


# ── P2: карантин мёртвых RPC ──────────────────────────────────────────────────────
def test_dead_rpc_is_quarantined_even_when_it_comes_from_env(monkeypatch):
    """Серверный `.env` Virginia держит RPC_WARM=https://base.lava.build, а .env код не
    контролирует — значит карантин обязан переживать env, а не только дефолт."""
    monkeypatch.setenv("RPC_WARM", "https://base.lava.build")
    assert config._rpc_env("RPC_WARM", "https://base.gateway.tenderly.co") \
        == "https://base.gateway.tenderly.co"


def test_dead_rpc_quarantine_ignores_trailing_slash(monkeypatch):
    monkeypatch.setenv("RPC_X", "https://base.lava.build/")
    assert config._rpc_env("RPC_X", "") == ""


def test_live_rpc_from_env_wins_over_default(monkeypatch):
    monkeypatch.setenv("RPC_X", "https://example-live.invalid")
    assert config._rpc_env("RPC_X", "https://base.gateway.tenderly.co") \
        == "https://example-live.invalid"


def test_lava_is_not_wired_anywhere_anymore():
    """Он сидел в четырёх пулах сразу; одного места правки было мало."""
    assert config.RPC_LAVA == ""
    assert "lava.build" not in (config.RPC_WARM or "")


# ── P2: ценовой HTTP-поллер — список эндпоинтов и бан на 410/402 ──────────────────
def test_price_http_pool_is_more_than_two_endpoints():
    """Было `[RPC_WARM, RPC_COLD]` — ровно два, один мёртвый, и ротация
    `(idx+1) % 2` через шаг возвращалась ровно в него (3 024 строки 410 за 3 часа)."""
    from workers.price_worker import _http_poll_urls
    urls = _http_poll_urls()
    assert len(urls) >= 4
    assert len(set(urls)) == len(urls)
    assert all(u for u in urls)
    assert not any("lava.build" in u for u in urls)


@pytest.mark.parametrize("text,code", [
    ("410 Client Error: Gone for url: https://base.lava.build/", 410),
    ("402 Client Error: Payment Required for url: https://x/", 402),
    ("429 Client Error: Too Many Requests for url: https://y/", 429),
    ("connection reset by peer", None),
])
def test_http_status_is_parsed_from_the_message(text, code):
    from workers.price_worker import _http_status_of
    assert _http_status_of(RuntimeError(text)) == code


def test_ban_statuses_cover_gone_and_payment_required():
    from workers.price_worker import _HTTP_BAN_STATUSES
    assert 410 in _HTTP_BAN_STATUSES and 402 in _HTTP_BAN_STATUSES
    assert 429 not in _HTTP_BAN_STATUSES     # 429 — это икота, банить нельзя


# ── P3: выбранная квота ≠ транзиентная ошибка ─────────────────────────────────────
@pytest.mark.parametrize("msg", [
    "402 Client Error: Payment Required",
    "Out of CU",
    "{'code': -32005, 'message': \"You've reached your monthly quota limit.\"}",
    "message: API key disabled, json-rpc code: -32051",
    "401 Client Error: Unauthorized",
])
def test_quota_errors_get_the_long_cooldown(msg):
    from services import rpc_protocol_pool as pp
    from services import rpc_cold_pool as cp
    from services import rpc_logs_pool as lp
    assert pp._is_quota_or_auth_error(msg)
    assert cp._is_quota_or_auth_error(msg)
    assert lp._is_quota_or_auth_error(msg)


def test_plain_rate_limit_is_still_a_short_cooldown():
    from services import rpc_protocol_pool as pp
    assert not pp._is_quota_or_auth_error("429 Client Error: Too Many Requests")


# ── P1: периметр подписан на фиды своих рынков ────────────────────────────────────
@pytest.mark.parametrize("sym,desc", [
    ("cbADA",  "ADA / USD"),
    ("cbDOGE", "DOGE / USD"),
    ("cbXRP",  "XRP / USD"),
    ("SOL",    "SOL / USD"),
])
def test_perimeter_symbols_have_a_chainlink_feed(sym, desc):
    """Символа нет в CHAINLINK_FEEDS → его нет ни в feed_map oracle_tx_worker'а, ни в
    preconf-вотче (resolve_aggregators читает этот же словарь) → preconf-форы нет вообще.
    Ровно так 28.08 был пропущен момент срабатывания cbADA/USDC."""
    assert sym in config.CHAINLINK_FEEDS
    assert config.CHAINLINK_FEEDS[sym].startswith("0x")
    assert sym not in config.CHAINLINK_LATEST_ANSWER_ONLY   # обычные прокси, latestRoundData ок


def test_preconf_watch_reads_the_same_dict_as_the_price_path():
    """Если resolve_aggregators перестанет читать CHAINLINK_FEEDS, добавление фида
    молча перестанет давать preconf-фору — тест держит эту связь."""
    import services.chainlink_aggregators as ca
    import inspect
    src = inspect.getsource(ca.resolve_aggregators)
    assert "CHAINLINK_FEEDS" in src


def test_engine_feeds_match_the_markets_we_actually_trade():
    """WETH/cbBTC были подписаны на адаптеры Aave — ДРУГИЕ инстансы фида, со своими
    раундами и своими моментами transmit'а, чем те, которыми оценивают рынки Morpho."""
    assert config.CHAINLINK_FEEDS["WETH"] == "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70"
    assert config.CHAINLINK_FEEDS["cbBTC"] == "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F"
    assert config.CHAINLINK_FEEDS["tBTC"] == config.CHAINLINK_FEEDS["cbBTC"]


# ── P4/B1: монотонность pending-раунда ────────────────────────────────────────────
def test_pending_price_rejects_an_older_round():
    """28.08 в логе: round=87528 → round=87527 (старше) → round=87529. Второй перезаписывал
    pending-цену назад во времени; класс — BUG-DUP-WBTC."""
    from cache.price_cache import (set_oracle_pending_price, get_oracle_pending_price,
                                   get_oracle_pending_stale_drops)
    sym = "TESTB1"
    set_oracle_pending_price(sym, 100.0, round_id=87528)
    assert get_oracle_pending_price(sym) == 100.0
    set_oracle_pending_price(sym, 99.0, round_id=87527)      # старше — отбросить
    assert get_oracle_pending_price(sym) == 100.0
    assert get_oracle_pending_stale_drops().get(sym, 0) >= 1
    set_oracle_pending_price(sym, 101.0, round_id=87529)     # новее — принять
    assert get_oracle_pending_price(sym) == 101.0


def test_pending_price_without_round_keeps_old_behaviour():
    """Источники без roundId не должны сломаться от нового гейта."""
    from cache.price_cache import set_oracle_pending_price, get_oracle_pending_price
    sym = "TESTB1B"
    set_oracle_pending_price(sym, 5.0)
    set_oracle_pending_price(sym, 6.0)
    assert get_oracle_pending_price(sym) == 6.0


# ── P4/B1: курсор по блоку в preconf-фиде ─────────────────────────────────────────
def test_preconf_ignores_logs_from_an_already_passed_block(monkeypatch):
    """Одна и та же чужая ликвидация переигрывалась 4 раза, последний — через 2 часа
    (тот же tx, тот же блок 50572467): после _SEEN_TTL=90s ключ выпадал и лог проходил
    как новый. Курсор монотонен и от TTL не зависит."""
    import services.flashblocks_feed as ff
    monkeypatch.setattr(ff, "_cursor_block", 0, raising=False)
    monkeypatch.setattr(ff, "_cursor_ts", 0.0, raising=False)
    assert ff._block_is_stale(50572467) is False     # первый — принимаем, курсор встал
    assert ff._block_is_stale(50572467) is False     # тот же блок — не «протухший»
    assert ff._block_is_stale(50572729) is False     # вперёд — принимаем
    assert ff._block_is_stale(50572669) is True      # НАЗАД — отбрасываем
    assert ff.get_cursor_block() == 50572729


def test_preconf_cursor_resets_if_the_node_stays_behind(monkeypatch):
    """Курсор не должен запирать фид навсегда, если нода реально откатилась назад."""
    import services.flashblocks_feed as ff
    monkeypatch.setattr(ff, "_cursor_block", 50572729, raising=False)
    monkeypatch.setattr(ff, "_cursor_ts", time.time() - (ff._CURSOR_RESET_SEC + 1),
                        raising=False)
    assert ff._block_is_stale(50570000) is False
    assert ff.get_cursor_block() == 50570000


def test_preconf_unknown_block_is_not_dropped(monkeypatch):
    import services.flashblocks_feed as ff
    monkeypatch.setattr(ff, "_cursor_block", 50572729, raising=False)
    assert ff._block_is_stale(0) is False


# ── P4/B4 (частично): мультирыночный заёмщик будится по ВСЕМ своим рынкам ─────────
def test_worst_position_record_carries_every_at_risk_market_asset():
    """Кэш записей и asset-индекс ключуются адресом, а фетчер отдаёт одну «худшую»
    позицию — значит тик по коллатералю второй позиции не будил бакет вообще.
    Запись теперь несёт символы ВСЕХ at-risk рынков заёмщика."""
    from services.morpho_positions_fetcher import MorphoPositionsFetcher
    import inspect
    src = inspect.getsource(MorphoPositionsFetcher.fetch_multi_user_positions_ex)
    assert "sensitive_assets" in src and "at_risk_markets" in src

    import workers.morpho_scan_worker as sw
    pub = inspect.getsource(sw._publish)
    assert "sensitive_assets" in pub


# ── Режим верификации: пороги опущены осознанно ───────────────────────────────────
def test_dust_thresholds_are_low_enough_for_the_2026_08_28_candle():
    """Три из четырёх реальных ликвидаций той свечи отсеклись порогом: $19.91, $55.21,
    $106.94. Пока движок не сделал НИ ОДНОГО исполнения, порог проверяет не экономику,
    а нашу веру в пайплайн."""
    assert config.MORPHO_MIN_DEBT_USD <= 19.0
    assert 0 < config.MORPHO_MIN_PROFIT_USD <= 1.0


def test_dust_thresholds_stay_env_overridable(monkeypatch):
    """Вернуть боевые значения после первых receipt'ов надо без правки кода."""
    import importlib
    monkeypatch.setenv("MORPHO_MIN_DEBT_USD", "200")
    monkeypatch.setenv("MORPHO_MIN_PROFIT_USD", "3")
    cfg = importlib.reload(config)
    try:
        assert cfg.MORPHO_MIN_DEBT_USD == 200.0
        assert cfg.MORPHO_MIN_PROFIT_USD == 3.0
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_execution_gate_is_not_loosened():
    """Гейт 28.08 отработал ВЕРНО: до блока ликвидации позиция была HF 1.0044, фаер по ней
    был бы гарантированным revert'ом. Снижаем порог пыли — не порог срабатывания."""
    assert config.MORPHO_HF_EXECUTION_THRESHOLD == 0.9997
    assert config.MORPHO_ONCHAIN_CONFIRM is True


# ── P2/P3: стартовый бутстрап цен тоже не должен стоять на одном base.org ─────────
def test_bootstrap_rpc_rotates_on_error():
    """`bootstrap_prices` держал ОДИН w3 из RPC_COLD (=base.org) и делал по нему 22
    последовательных вызова: в логе старта 28.08 — 13 строк `bootstrap_prices … 429` и
    итог «prices bootstrapped: 7/16». Половина периметра стартовала без цены."""
    import main

    class _Boom:
        def __init__(self, name):
            self.name = name

    calls = []

    rpc = main._BootstrapRPC(_Boom("first"))
    assert rpc.attempts >= 5              # переданный w3 + список поллера

    def _fn(w3):
        calls.append(w3)
        if len(calls) < 3:
            raise RuntimeError("429 Client Error: Too Many Requests")
        return "price"

    val, err = rpc.call(_fn, "WETH")
    assert err is None and val == "price"
    assert len(calls) == 3                       # два отказа → две ротации
    assert calls[0] is rpc._first                # первым пробуем переданный w3


def test_bootstrap_rpc_keeps_the_working_endpoint_for_the_next_symbol():
    """Индекс не сбрасывается между символами: если base.org уже 429-ит, следующий символ
    начинает с того, кто только что ответил."""
    import main
    rpc = main._BootstrapRPC(object())
    rpc.call(lambda w3: (_ for _ in ()).throw(RuntimeError("429")), "X")
    idx_after = rpc._idx
    assert idx_after >= 0
    rpc.call(lambda w3: "ok", "Y")
    assert rpc._idx == idx_after                 # успех — эндпоинт не меняем


def test_bootstrap_rpc_gives_up_after_the_whole_list():
    import main
    rpc = main._BootstrapRPC(object())
    val, err = rpc.call(lambda w3: (_ for _ in ()).throw(RuntimeError("429")), "Z")
    assert val is None and err is not None
