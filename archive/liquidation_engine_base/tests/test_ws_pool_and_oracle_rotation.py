"""Фиксы дефектов, найденных в логе Virginia при деплое 2026-09-03.

Два независимых от разбора пролива дефекта, оба — «отказ, который не приводит
к переключению»:

  1. `[MORPHO_WS] Could not connect: …alchemy… Retries exceeded` каждые ~28 с;
     `[ORACLE_AIO] price_feed_loop` тратил ~3 минуты на тот же мёртвый узел при
     КАЖДОМ реконнекте. Замер с сервера: Alchemy WSS отдаёт HTTP 429 НА
     РУКОПОЖАТИИ, при живых Chainstack (53 мс), dRPC (167 мс), ZAN (1820 мс).
  2. `[ORACLE_AIO] get_logs error: 408 base.drpc.org` каждые ~7 с сутками —
     ротация в этом цикле срабатывала ТОЛЬКО на 429.
"""

import time

import pytest

import config


class TestWsEndpointPool:
    @pytest.fixture(autouse=True)
    def _clean(self):
        import services.ws_endpoint_pool as wsp
        wsp.reset()
        yield
        wsp.reset()

    def test_fallbacks_are_ordered_by_measurement(self):
        """Chainstack (53 мс) обязан идти раньше dRPC (167 мс) и ZAN (1820 мс).
        До этого фикса он не был подключён НИ К ОДНОМУ пулу."""
        import services.ws_endpoint_pool as wsp
        c = wsp.candidates()
        assert len(c) >= 2
        hosts = [u.split("//")[-1].split("/")[0] for u in c]
        if config.WS_ORACLE:
            assert c[0] == config.WS_ORACLE
        if any("chainstack" in h for h in hosts) and any("drpc" in h for h in hosts):
            assert (hosts.index(next(h for h in hosts if "chainstack" in h))
                    < hosts.index(next(h for h in hosts if "drpc" in h)))
        if any("zan" in h for h in hosts) and any("drpc" in h for h in hosts):
            assert (hosts.index(next(h for h in hosts if "drpc" in h))
                    < hosts.index(next(h for h in hosts if "zan" in h)))

    def test_handshake_429_gets_a_long_cooldown_not_a_retry(self):
        """429 на рукопожатии — это «мы превысили лимит». Ретрай его не лечит, а
        поддерживает: morpho-воркер долбил Alchemy каждые 3 с часами."""
        import services.ws_endpoint_pool as wsp
        url = wsp.candidates()[0]
        cd = wsp.mark_fail(url, Exception(
            "server rejected WebSocket connection: HTTP 429"))
        assert cd == config.WS_LIMIT_COOLDOWN_SEC
        assert not wsp.is_available(url)
        assert wsp.get_stats()[url]["limit"] == 1

    def test_transient_error_gets_the_short_cooldown(self):
        import services.ws_endpoint_pool as wsp
        url = wsp.candidates()[0]
        cd = wsp.mark_fail(url, TimeoutError("connection reset"))
        assert cd == config.WS_ERROR_COOLDOWN_SEC
        assert wsp.get_stats()[url]["limit"] == 0

    def test_cooled_endpoint_is_skipped_by_every_worker(self):
        """Кулдаун общий: пока Alchemy остывает, его пропускают ОБА воркера,
        а не каждый по своему локальному счётчику."""
        import services.ws_endpoint_pool as wsp
        c = wsp.candidates()
        wsp.mark_fail(c[0], Exception("HTTP 429"))
        assert wsp.pick() == c[1]
        assert wsp.pick() == c[1]

    def test_success_clears_the_cooldown(self):
        import services.ws_endpoint_pool as wsp
        url = wsp.candidates()[0]
        wsp.mark_fail(url, Exception("HTTP 429"))
        assert wsp.pick() != url
        wsp.mark_ok(url)
        assert wsp.pick() == url

    def test_all_cooled_returns_the_soonest_to_recover(self):
        """Молчать совсем хуже, чем попробовать наименее безнадёжный."""
        import services.ws_endpoint_pool as wsp
        c = wsp.candidates()
        for u in c:
            wsp.mark_fail(u, Exception("HTTP 429"))
        time.sleep(0.01)
        wsp.mark_fail(c[-1], Exception("HTTP 429"))    # у последнего кулдаун свежее
        assert wsp.pick() == c[0]

    def test_morpho_ws_no_longer_has_a_dead_single_url_list(self):
        """`urls = [WS_ORACLE]` + `if len(urls) > 1` — ветка переключения была
        недостижима по построению."""
        import inspect
        import services.morpho_ws_discovery as mws
        src = inspect.getsource(mws)
        # Только исполняемые строки: старая конструкция цитируется в комментарии,
        # объясняющем фикс, и это правильно — но проверять надо код.
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        assert "urls = [u for u in [WS_ORACLE] if u]" not in code
        assert "len(urls) > 1" not in code
        assert "_wsp.pick()" in code
        assert "_wsp.mark_fail" in code
        # Плоский sleep(3) заменён экспоненциальным бэкоффом.
        assert "await asyncio.sleep(3)" not in code
        assert "_RECONNECT_MAX_SEC" in code

    def test_price_feed_loop_no_longer_resets_to_the_dead_primary(self):
        """`_ws_url_idx = 0` после подписки означал возврат на Alchemy при КАЖДОМ
        реконнекте: ~3 минуты слепоты, потом снова dRPC, и так по кругу."""
        import inspect
        import workers.sniper_oracle as so
        src = inspect.getsource(so.price_feed_loop)
        assert "_ws_url_idx = 0" not in src
        assert "_wsp.pick(" in src
        assert "_wsp.mark_ok(" in src


class TestOracleLogsRotation:
    def test_rotation_is_not_limited_to_429(self):
        """Ротация была только на 429 — 408 от dRPC печатался и цикл оставался на
        мёртвом URL навсегда (сутки лога `get_logs error: 408`)."""
        import inspect
        import workers.sniper_oracle as so
        src = inspect.getsource(so.oracle_logs_loop)
        i = src.index("except Exception as _gl_err")
        tail = src[i:i + 2500]
        assert "_rotate_url(" in tail
        # Ветка «просто напечатать и continue» на не-429 больше не существует.
        assert 'print(f"[ORACLE_AIO] get_logs error: {_gl_err}")' not in tail

    def test_drpc_is_no_longer_the_head_of_the_pool(self):
        """Замер с Virginia 03.09: dRPC — 408 даже на eth_blockNumber. С R2 (27.09)
        бесключевой dRPC из пула убран вовсе, голова — publicnode (см. test_rpc_r2_2026_09_27)."""
        import workers.sniper_oracle as so
        pool = so._ORACLE_LOGS_URL_POOL
        assert pool, "пул не может быть пустым"
        assert "drpc" not in pool[0]
        assert config.RPC_DRPC not in pool

    def test_pool_has_no_duplicates(self):
        """Ankr стоял в списке дважды ([3] и [7]) — второй слот тратил цикл ротации."""
        import workers.sniper_oracle as so
        pool = so._ORACLE_LOGS_URL_POOL
        assert len(pool) == len(set(pool))

    def test_publicnode_is_back_in_the_logs_pool(self):
        """03.09 publicnode отдавал getLogs 403 на 500 блоках и был исключён. 27.09 (R2):
        окно 500 — 53 мс, ожил; но 4 Гц не держит (429 на 170-й с) — он в пуле ради
        догонялки, не головой (голова — blastapi, см. test_rpc_r2_2026_09_27)."""
        import workers.sniper_oracle as so
        assert config.RPC_PUBLICNODE in so._ORACLE_LOGS_URL_POOL
        assert so._ORACLE_LOGS_URL_POOL[0] != config.RPC_PUBLICNODE


class TestWsErrorClassification:
    """web3.WebSocketProvider делает свои внутренние ретраи и наружу отдаёт
    обобщённое `Could not connect to: … Retries exceeded max of 5` — настоящая
    причина (`HTTP 429`) остаётся в цепочке `__cause__`. На живом деплое 03.09
    это дало Alchemy кулдаун 30 с вместо 300 с."""

    @pytest.fixture(autouse=True)
    def _clean(self):
        import services.ws_endpoint_pool as wsp
        wsp.reset()
        yield
        wsp.reset()

    def _wrapped_429(self):
        class InvalidStatusCode(Exception):
            def __init__(self):
                super().__init__("server rejected WebSocket connection: HTTP 429")
                self.status_code = 429
        try:
            raise InvalidStatusCode()
        except Exception as inner:
            try:
                raise ConnectionError(
                    "Could not connect to: wss://base-mainnet.g.alchemy.com/v2/xxx. "
                    "Retries exceeded max of 5.") from inner
            except Exception as outer:
                return outer

    def test_nested_429_gets_the_long_cooldown(self):
        import services.ws_endpoint_pool as wsp
        exc = self._wrapped_429()
        assert "429" not in str(exc), "верхнее сообщение действительно прячет причину"
        url = wsp.candidates()[0]
        assert wsp.mark_fail(url, exc) == config.WS_LIMIT_COOLDOWN_SEC
        assert wsp.get_stats()[url]["limit"] == 1

    def test_status_code_attribute_is_enough(self):
        import services.ws_endpoint_pool as wsp

        class Rejected(Exception):
            status_code = 403

        url = wsp.candidates()[0]
        assert wsp.mark_fail(url, Rejected("rejected")) == config.WS_LIMIT_COOLDOWN_SEC

    def test_plain_network_error_stays_short(self):
        import services.ws_endpoint_pool as wsp
        url = wsp.candidates()[0]
        assert wsp.mark_fail(url, ConnectionResetError("reset by peer")) \
            == config.WS_ERROR_COOLDOWN_SEC

    def test_label_distinguishes_providers(self):
        """`host.split('.')[0]` давал `base-mainnet` и для Alchemy, и для
        Chainstack — в heartbeat это выглядело как один и тот же эндпоинт."""
        import services.ws_endpoint_pool as wsp
        assert wsp.label("wss://base-mainnet.g.alchemy.com/v2/k") == "alchemy"
        assert wsp.label("wss://base-mainnet.core.chainstack.com/x") == "chainstack"
        assert wsp.label("wss://base.drpc.org") == "drpc"
        assert wsp.label("wss://api.zan.top/base") == "zan"
        assert wsp.label("") == "?"


class TestNoPaidDependency:
    """🔴 2026-09-04: у Alchemy исчерпана МЕСЯЧНАЯ КВОТА — одиночный запрос с сервера
    отдаёт `429 Monthly capacity limit exceeded` по всем трём платным ролям сразу.
    Две из них ломали продакшн молча: receipt-путь и второе (последнее при
    _CONFIRM_MAX_ENDPOINTS=2) звено авторитетной fail-CLOSED цепочки confirm'а.

    Бенч на РЕАЛЬНОМ payload'е confirm'а с Virginia (12 послед. + всплеск ×8):
        Chainstack 10ms · publicnode 16ms · blastapi 22ms · Alchemy 0/12.
    """

    def test_confirm_chain_second_link_is_a_measured_live_endpoint(self):
        """Звено №2 — то, что реально решает судьбу файра, когда preconf не смог."""
        import workers.morpho_gate as mg
        mg._confirm_fetchers = []
        try:
            chain = mg._get_confirm_fetchers()
            regular = [n for n, _f, t in chain if t != "pending"]
            assert regular, "в цепочке должны быть не-preconf звенья"
            assert regular[0] == "Chainstack"
            assert regular[:3] == ["Chainstack", "publicnode", "blastapi"]
        finally:
            mg._confirm_fetchers = []

    # test_alchemy_is_demoted_but_not_deleted снят R4 (27.09): Alchemy не используем —
    # см. tests/test_rpc_r4_no_alchemy_2026_09_27.py.

    def test_receipt_path_is_a_rotating_list_not_a_static_or(self):
        """`RPC_RECEIPT or RPC_NATIVE` выбирает NATIVE только если переменная ПУСТА.
        Мёртвый-но-заданный Alchemy означал отсутствие фолбэка вообще."""
        import inspect
        import services.receipt_collector as rc
        src = inspect.getsource(rc._get_receipt_w3)
        assert 'getattr(config, "RPC_RECEIPT", "") or config.RPC_NATIVE' not in src
        urls = rc._receipt_urls()
        assert len(urls) >= 3
        assert "chainstack" in urls[0]
        if config.RPC_RECEIPT:
            assert urls.index(config.RPC_RECEIPT) == len(urls) - 1

    def test_receipt_reconnect_points_actually_rotate(self):
        """Переподключение к ТОМУ ЖЕ упавшему узлу ничего не чинит."""
        import inspect
        import services.receipt_collector as rc
        src = inspect.getsource(rc.receipt_collector_loop)
        assert src.count("rotate=True") >= 2

    def test_receipt_rotation_advances(self):
        import services.receipt_collector as rc
        rc._receipt_idx = 0
        first = rc._get_receipt_w3(rotate=False).provider.endpoint_uri
        second = rc._get_receipt_w3(rotate=True).provider.endpoint_uri
        assert first != second
        rc._receipt_idx = 0

    def test_every_wss_consumer_uses_the_shared_pool(self):
        """🔴 Третий потребитель нашёлся уже ПОСЛЕ деплоя: `[PRICE] WebSocket error …
        Retries exceeded` продолжал долбить Alchemy в одиночку, когда два других
        воркера уже переехали на Chainstack. Локальный список кандидатов = состояние,
        которого не видит никто, — этот тест не даёт завести четвёртый такой."""
        import inspect
        import services.morpho_ws_discovery as mws
        import workers.price_worker as pw
        import workers.sniper_oracle as so
        for mod, fn in ((mws, None), (pw, "_ws_price_worker"), (so, "price_feed_loop")):
            src = inspect.getsource(getattr(mod, fn) if fn else mod)
            code = "\n".join(l for l in src.splitlines()
                             if not l.lstrip().startswith("#"))
            assert "_wsp.pick(" in code, f"{mod.__name__}: не использует общий пул"
            assert "_wsp.mark_fail(" in code, f"{mod.__name__}: не сообщает об отказе"
            # Локальный список WSS-кандидатов заводить нельзя — только candidates().
            assert "WS_ORACLE_FALLBACK, WSS_ZAN" not in code, \
                f"{mod.__name__}: локальный список кандидатов вернулся"
