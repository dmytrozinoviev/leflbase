"""R2 RPC-ревизии 27.09 (docs/2026-09-27_RPC_REVISION.md): oracle-логи и preconf-фид
отвязаны от base.org.

Что было в логе Lightsail 27.09:
  • oracle_logs_loop (4 Гц) выжигал квоты по очереди: 2 ч 19 мин на AllThatNode → квота
    кончилась → обход Thirdweb-key 401 → Tenderly → base.org; обход мёртвых стоил ~19 с;
  • как только луп садился на base.org (09:40, 10:22), preconf-фид шёл в ~60 poll error
    за 10 мин: лимит у mainnet.base.org и mainnet-preconf.base.org общий;
  • фолбэки фида были ложными: publicnode на его вызове — ReadTimeout 20/20;
  • после рестарта луп 5 минут шёл с пустой картой агрегаторов.
"""

import asyncio
import time

import pytest

import config


DEAD_HOSTS = ("rpc.ankr.com", "blockpi", "allthatnode", "thirdweb", "lava.build",
              "tatum", "dwellir", "blockreq", "nodereal", "1rpc.io")


def _host(u: str) -> str:
    return u.split("//")[-1].split("/")[0]


# ── пул oracle-логов ─────────────────────────────────────────────────────────────
class TestOracleLogsPool:
    def test_no_base_org_and_no_dead_providers(self):
        import workers.sniper_oracle as so
        hosts = [_host(u) for u in so._ORACLE_LOGS_URL_POOL]
        assert hosts, "пул не может быть пустым"
        assert not any(h.endswith("base.org") for h in hosts), hosts
        for dead in DEAD_HOSTS:
            assert not any(dead in h for h in hosts), (dead, hosts)

    def test_keyless_provider_that_held_4hz_heads_the_pool(self):
        """4 Гц на ключевом узле = квота за часы (AllThatNode 27.09). Голова — без ключа и
        прошедшая soak 4 Гц × 10 мин: blastapi 4187/4187. publicnode — 429 на 170-й с."""
        import workers.sniper_oracle as so
        pool = so._ORACLE_LOGS_URL_POOL
        assert pool[0] == config.RPC_BLASTAPI
        # OLC (02.11): Chainstack в пуле только по ORACLE_LOGS_CHAINSTACK=1 (потолок RPC_BUDGET)
        if config.RPC_CHAINSTACK and getattr(config, "ORACLE_LOGS_CHAINSTACK", False):
            assert pool[1] == config.RPC_CHAINSTACK
        elif config.RPC_CHAINSTACK:
            assert config.RPC_CHAINSTACK not in pool
        # догонялку (окно 500) обязан уметь хоть кто-то в пуле
        assert config.RPC_PUBLICNODE in pool or config.RPC_TENDERLY in pool

    def test_sentinel_read_url_is_not_base_org(self):
        """sentinel/poll_fire ходят в _ONCHAIN_READ_URL каждые 15 мс в горячую секунду."""
        import workers.sniper_oracle as so
        assert not _host(so._ONCHAIN_READ_URL).endswith("base.org")


class TestCooldownClasses:
    def test_auth_and_payment_errors_are_dead_for_long(self):
        import workers.sniper_oracle as so
        for t in ("401, message='Unauthorized'", "402 Payment Required", "HTTP 403 Forbidden",
                  "-32001 You've reached the usage limit"):
            assert so._logs_cooldown_for(t) == so._LOGS_DEAD_COOLDOWN_SEC, t

    def test_rate_limit_is_medium(self):
        import workers.sniper_oracle as so
        assert so._logs_cooldown_for("429, message='Too Many Requests'") == so._LOGS_LIMIT_COOLDOWN_SEC

    def test_transient_is_short(self):
        import workers.sniper_oracle as so
        assert so._logs_cooldown_for("ReadTimeout") == so._LOGS_ERROR_COOLDOWN_SEC
        assert so._logs_cooldown_for("slow") == so._LOGS_ERROR_COOLDOWN_SEC

    def test_key_inside_url_does_not_fake_a_status(self):
        """aiohttp кладёт URL с ключом в текст ошибки; hex-ключ может содержать «403»."""
        import workers.sniper_oracle as so
        err = ("429, message='Too Many Requests', "
               "url=URL('https://base-mainnet.core.chainstack.com/ab403cd401ef')")
        assert so._logs_cooldown_for(err) == so._LOGS_LIMIT_COOLDOWN_SEC
        assert "ab403cd401ef" not in so._mask_urls(err)


class TestRotationIndex:
    @pytest.fixture(autouse=True)
    def _clean(self):
        import workers.sniper_oracle as so
        so._logs_url_cool_until.clear()
        yield
        so._logs_url_cool_until.clear()

    def test_next_skips_cooled(self):
        import workers.sniper_oracle as so
        pool = ["a", "b", "c", "d"]
        now = time.time()
        so._logs_url_cool_until["b"] = now + 900
        so._logs_url_cool_until["c"] = now + 900
        assert so._next_logs_idx(pool, 0, now) == 3

    def test_all_cooled_returns_soonest(self):
        import workers.sniper_oracle as so
        pool = ["a", "b", "c"]
        now = time.time()
        so._logs_url_cool_until.update({"a": now + 900, "b": now + 60, "c": now + 900})
        assert so._next_logs_idx(pool, 0, now) == 1
        assert so._preferred_logs_idx(pool, now) == 1

    def test_preferred_is_head_once_it_recovers(self):
        import workers.sniper_oracle as so
        pool = ["a", "b", "c"]
        now = time.time()
        so._logs_url_cool_until["a"] = now - 1
        assert so._preferred_logs_idx(pool, now) == 0


# ── сам луп: поведение на фейковом AsyncWeb3 ───────────────────────────────────────
class _FakeEth:
    def __init__(self, url, script):
        self._url = url
        self._script = script

    @property
    def block_number(self):
        async def _bn():
            self._script["calls"].append(self._url)
            err = self._script["bn_err"].get(self._url)
            if err:
                raise RuntimeError(err)
            self._script["head"] += 1
            return self._script["head"]
        return _bn()

    async def get_logs(self, _flt):
        return []


class _FakeProvider:
    def __init__(self, url):
        self.url = url

    async def disconnect(self):
        pass


def _install_fake_web3(monkeypatch, script):
    import web3
    import web3.providers

    class _W3:
        def __init__(self, provider):
            self.provider = provider
            self.eth = _FakeEth(provider.url, script)

        @staticmethod
        def to_checksum_address(a):
            return a

    monkeypatch.setattr(web3, "AsyncWeb3", _W3)
    monkeypatch.setattr(web3.providers, "AsyncHTTPProvider", _FakeProvider)
    # BR2b: клиенты oracle_logs_loop создаёт services.web3_factory.make_async_w3
    import services.web3_factory as _wf
    monkeypatch.setattr(_wf, "make_async_w3",
                        lambda url, timeout=None, request_kwargs=None: _W3(_FakeProvider(url)))


def _run_loop(monkeypatch, until, timeout=5.0):
    import workers.sniper_oracle as so
    from core.kill_switch import KILL_EVENT

    async def _main():
        task = asyncio.create_task(so.oracle_logs_loop(None, "0x0"))
        t0 = time.time()
        while not until() and time.time() - t0 < timeout:
            await asyncio.sleep(0.005)
        KILL_EVENT.set()
        await asyncio.wait_for(task, 2.0)

    try:
        asyncio.run(_main())
    finally:
        KILL_EVENT.clear()


@pytest.fixture
def loop_env(monkeypatch):
    import workers.sniper_oracle as so
    import services.chainlink_aggregators as ca
    so._logs_url_cool_until.clear()
    monkeypatch.setattr(so, "_ORACLE_LOGS_URL_POOL", ["http://a", "http://b", "http://c"])
    monkeypatch.setattr(config, "ORACLE_TX_SCAN_SEC", 0.0)
    script = {"calls": [], "bn_err": {}, "head": 100}
    _install_fake_web3(monkeypatch, script)
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: {"0xagg": "WETH"})
    monkeypatch.setattr(ca, "resolve_aggregators", lambda: {"0xagg": "WETH"})
    yield so, script, ca
    so._logs_url_cool_until.clear()


def test_dead_provider_rotates_immediately_and_is_cooled_long(loop_env, monkeypatch):
    """07:17 обход Ankr 401 → BlockPI 402 стоил ~19 с: на не-429 луп ждал 3 ошибки подряд."""
    so, script, _ = loop_env
    script["bn_err"]["http://a"] = "401, message='Unauthorized'"
    _run_loop(monkeypatch, until=lambda: script["calls"].count("http://b") >= 3)
    assert script["calls"].count("http://a") == 1, "мёртвый узел — одна попытка, не три"
    assert so._logs_url_cool_until["http://a"] - time.time() > so._LOGS_LIMIT_COOLDOWN_SEC


def test_loop_returns_to_the_head_when_it_recovers(loop_env, monkeypatch):
    """AllThatNode держал луп 2 ч 19 мин: с резерва не возвращались, пока тот не упадёт."""
    so, script, _ = loop_env
    monkeypatch.setattr(so, "_LOGS_HEAD_RETRY_SEC", 0.0)
    script["bn_err"]["http://a"] = "429 Too Many Requests"
    orig_sleep = asyncio.sleep

    async def _fast_sleep(d, *a, **k):
        await orig_sleep(0)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    def _recovered():
        # как только ушли с головы — «оживляем» её и снимаем кулдаун
        if "http://b" in script["calls"] and script["bn_err"].get("http://a"):
            script["bn_err"].pop("http://a")
            so._logs_url_cool_until["http://a"] = 0.0
        tail = script["calls"][script["calls"].index("http://b"):] if "http://b" in script["calls"] else []
        return "http://a" in tail
    _run_loop(monkeypatch, until=_recovered)
    b = script["calls"].index("http://b")
    assert "http://a" in script["calls"][b:], "луп не вернулся к голове пула"


def test_empty_map_at_start_picks_up_the_shared_map(loop_env, monkeypatch):
    """27.09: старт 10:14:50 с пустой картой, общая готова в 10:15:20, луп взял её в 10:20."""
    so, script, ca = loop_env
    state = {"shared": {}}
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: state["shared"])
    monkeypatch.setattr(ca, "resolve_aggregators", lambda: {})
    seen = []
    orig = _FakeEth.get_logs

    async def _gl(self, flt):
        seen.append(list(flt["address"]))
        return await orig(self, flt)
    monkeypatch.setattr(_FakeEth, "get_logs", _gl)

    def _until():
        if len(script["calls"]) >= 3:
            state["shared"] = {"0xagg": "WETH"}
        return bool(seen)
    _run_loop(monkeypatch, until=_until)
    assert seen and seen[0] == ["0xagg"]


# ── preconf-фид ──────────────────────────────────────────────────────────────────
class TestPreconfFeedSources:
    def test_feed_sources_have_no_false_fallbacks(self):
        import services.flashblocks_feed as fb
        urls = fb._preconf_urls()
        hosts = [_host(u) for u in urls]
        assert hosts[0] == "mainnet-preconf.base.org"
        assert "mainnet.base.org" not in hosts, "лимит общий с mainnet-preconf"
        assert not any("publicnode" in h for h in hosts), "ReadTimeout 20/20 на этом вызове"
        assert len(urls) >= 2, "фиду нужен хотя бы один фолбэк"
        if config.RPC_BLASTAPI:
            assert config.RPC_BLASTAPI in urls
        if config.RPC_CHAINSTACK:
            assert urls[1] == config.RPC_CHAINSTACK

    def test_confirm_chain_list_is_untouched(self):
        """confirm (eth_call@pending) R2 не проверял — его список остаётся прежним."""
        assert any("mainnet-preconf.base.org" in u for u in config.RPC_FLASHBLOCKS_PRECONF_URLS)

    def test_mask_hides_keys(self):
        import services.flashblocks_feed as fb
        e = "429 Client Error: Too Many Requests for url: https://base-mainnet.core.chainstack.com/SECRETKEY"
        assert "SECRETKEY" not in fb._mask(e)
        assert "base-mainnet.core.chainstack.com" in fb._mask(e)

    def test_heartbeat_names_do_not_collide(self, monkeypatch):
        """Chainstack и blastapi оба `base-mainnet.…` — по первой метке слипались."""
        import services.flashblocks_feed as fb
        import workers.morpho_scan_worker as msw
        monkeypatch.setattr(fb, "get_endpoint_stats", lambda: {
            "https://mainnet-preconf.base.org": {"ok": 5, "err": 1, "cooldown_left": 0},
            "https://base-mainnet.core.chainstack.com/k": {"ok": 2, "err": 0, "cooldown_left": 0},
            "https://base-mainnet.public.blastapi.io": {"ok": 1, "err": 0, "cooldown_left": 0},
        })
        s = msw._preconf_ep_summary()
        assert "mainnet-preconf=5/1" in s
        assert "chainstack=2/0" in s and "blastapi=1/0" in s
