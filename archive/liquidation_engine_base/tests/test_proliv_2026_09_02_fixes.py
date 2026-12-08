"""Фиксы по разбору пролива 2026-09-02 (cbXRP/USDC, два реверта, Atlas 98.6%).

Источник: docs/fixes/2026-09-02_PROLIV_CBXRP_REVERTS_ATLAS_DOMINANCE.md
План:     docs/fixes/2026-09-03_FIXPLAN_PROLIV_CBXRP.md

Каждый тест держит одно измеренное число того дня, а не абстрактное свойство.
"""

import time
import types

import pytest

import config


# ── G1: preconf-фид больше не стоит на одном узле ────────────────────────────────
class TestPreconfFailover:
    def test_three_measured_sources_are_configured(self):
        """Замер 2026-09-03 (curl): растущий pending и getLogs(pending) отдают
        mainnet-preconf.base.org, mainnet.base.org и base-rpc.publicnode.com.
        drpc/1rpc отстают на сотни блоков и в списке быть не должны."""
        urls = config.RPC_FLASHBLOCKS_PRECONF_URLS
        assert len(urls) >= 3
        assert any("mainnet-preconf.base.org" in u for u in urls)
        assert any("mainnet.base.org" in u for u in urls)
        assert any("publicnode" in u for u in urls)
        assert not any("drpc" in u or "1rpc" in u for u in urls)

    def test_timeout_and_backoff_stay_inside_one_block(self):
        """Блок Base = 2 с. Таймаут 4 с (было) ослеплял фид на два блока, backoff до
        10 с — на пять. Слепота дольше блока недопустима: источников три."""
        import services.flashblocks_feed as fb
        assert fb._REQ_TIMEOUT <= 2.0
        assert fb._MAX_BACKOFF <= 2.0

    def test_rpc_falls_over_to_next_endpoint_in_the_same_tick(self, monkeypatch):
        """02.09 ReadTimeout пришёл ровно в секунду блока с transmit'ом. Он обязан
        стоить нам следующего узла, а не события."""
        import services.flashblocks_feed as fb
        fb._ep_cooldown.clear()
        fb._ep_stats.clear()
        calls: list = []

        def _fake(session, url, method, params):
            calls.append(url)
            if "preconf" in url:
                raise TimeoutError("ReadTimeout")
            return [{"ok": True}]

        monkeypatch.setattr(fb, "_rpc_at", _fake)
        # PG (02.11): eth_getLogs preconf не получает вовсе (FLASHBLOCKS_METHOD_SKIP) — переход
        # «упал → следующий в том же тике» проверяем на методе, который preconf отдаёт.
        res = fb._rpc(object(), "eth_getBlockByNumber", ["pending", False])
        assert res == [{"ok": True}]
        assert len(calls) >= 2, "упавший узел обязан уступить следующему в том же тике"

    def test_dead_endpoint_goes_on_cooldown_not_the_whole_feed(self, monkeypatch):
        import services.flashblocks_feed as fb
        fb._ep_cooldown.clear()
        fb._ep_stats.clear()
        monkeypatch.setattr(fb, "_rpc_at",
                            lambda s, url, m, p: (_ for _ in ()).throw(RuntimeError("429"))
                            if "preconf" in url else "ok")
        fb._rpc(object(), "eth_blockNumber", [])
        stats = fb.get_endpoint_stats()
        bad = [u for u in stats if "preconf" in u][0]
        assert stats[bad]["err"] >= 1
        assert stats[bad]["cooldown_left"] > 0
        assert not fb._ep_available(bad, time.time())

    def test_armed_cadence_when_a_position_sits_at_the_line(self, monkeypatch):
        """Прежний `_is_armed` был истинным только при уже присайненной/летящей tx —
        то есть в секунду transmit'а фид стоял на idle=1s (полблока Base)."""
        import services.flashblocks_feed as fb
        from cache import morpho_watchlist as mwl

        fb._near_liq_cache = (0.0, False)
        pos = types.SimpleNamespace(onchain_hf=1.004)
        monkeypatch.setattr(mwl, "snapshot", lambda: {"cbXRP": {"0xabc": pos}})
        assert fb._has_near_liq_position() is True

        fb._near_liq_cache = (0.0, False)
        healthy = types.SimpleNamespace(onchain_hf=1.9)
        monkeypatch.setattr(mwl, "snapshot", lambda: {"cbXRP": {"0xabc": healthy}})
        assert fb._has_near_liq_position() is False
        fb._near_liq_cache = (0.0, False)


# ── G2: confirm в своём пуле потоков + circuit-breaker ───────────────────────────
class TestConfirmPool:
    def test_pool_is_bigger_than_the_parallel_candidate_batch(self):
        """Дефолтный executor asyncio = min(32, cpu+4) = 6 на двух vCPU Virginia, при
        MORPHO_PARALLEL_CANDIDATES=8 — каскад сериализовался (2 625 мс до отправки
        02.09 против 512 мс 30.08)."""
        assert config.MORPHO_CONFIRM_POOL_WORKERS >= config.MORPHO_PARALLEL_CANDIDATES
        assert config.HOT_LOOP_EXECUTOR_WORKERS >= config.MORPHO_PARALLEL_CANDIDATES

    def test_pool_is_created_once_and_sized(self):
        import workers.morpho_gate as mg
        p1 = mg._get_confirm_pool()
        p2 = mg._get_confirm_pool()
        assert p1 is p2
        assert p1._max_workers == config.MORPHO_CONFIRM_POOL_WORKERS

    def test_breaker_opens_after_n_failures_and_drops_the_preconf_leg(self):
        import workers.morpho_gate as mg
        mg._preconf_cb.update({"errors": 0, "open_until": 0.0, "trips": 0})
        assert mg._preconf_cb_open() is False
        for _ in range(mg._CB_ERRORS):
            mg._preconf_cb_note(False)
        assert mg._preconf_cb_open() is True
        assert mg.get_confirm_breaker_stats()["trips"] == 1
        # Успешный вердикт закрывает breaker.
        mg._preconf_cb["open_until"] = 0.0
        mg._preconf_cb_note(True)
        assert mg._preconf_cb["errors"] == 0

    def test_only_one_preconf_head_is_tried_per_confirm(self, monkeypatch):
        """Голов несколько (живучесть), но бюджет времени одного confirm'а не растёт."""
        import workers.morpho_gate as mg
        mg._preconf_cb.update({"errors": 0, "open_until": 0.0, "trips": 0})
        tried: list = []

        class _F:
            def __init__(self, name):
                self.name = name

            def confirm_liquidatable(self, borrower, record, block_tag=None):
                tried.append((self.name, block_tag))
                return (None, None, None)

        chain = [("preconf", _F("preconf"), "pending"),
                 ("preconf2", _F("preconf2"), "pending"),
                 ("preconf3", _F("preconf3"), "pending"),
                 ("Alchemy", _F("Alchemy"), None)]
        monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: chain)
        mg._confirm_sync("0xabc", {})
        pending_tried = [t for t in tried if t[1] == "pending"]
        assert len(pending_tried) == 1, "на один confirm — ровно одна preconf-голова"


# ── G3: латентность меряет то, что называет ─────────────────────────────────────
class TestHonestLatency:
    def test_stage_line_only_prints_measured_transitions(self):
        from workers.sniper_broadcast import _format_stages
        assert _format_stages({}, 100.0, 101.0) == ""
        st = {"t_price_event": 100.0, "t_wake": 100.34, "t_gate": 100.4,
              "t_confirm_start": 100.45, "t_confirm_done": 102.9,
              "t_calldata": 102.95, "t_sign": 102.97, "confirm_src": "preconf@pending"}
        out = _format_stages(st, 100.34, 103.0)
        assert "feed=340" in out          # 340 мс от цены до пробуждения — замер 02.09
        assert "confirm=2450" in out      # именно confirm и съел бюджет
        assert "src=preconf@pending" in out

    def test_missing_stage_is_omitted_not_zeroed(self):
        """Старый лог печатал hf=0.0ms decision=0.0ms — «не измеряется» выглядело как
        «мгновенно», и разбор пролива пришлось делать по journald и ончейн-скану."""
        from workers.sniper_broadcast import _format_stages
        out = _format_stages({"t_wake": 100.0, "t_sign": 100.5}, 100.0, 100.6)
        assert "confirm=" not in out
        assert "gate=" not in out
        assert "bcast=100" in out

    def test_price_event_timestamp_is_exposed(self):
        import cache.price_cache as pc
        pc.set_oracle_pending_price("cbXRP", 1.3266, round_id=10_270)
        ts = pc.get_oracle_pending_at("cbXRP")
        assert ts is not None and abs(ts - time.time()) < 5.0
        assert pc.get_oracle_pending_at("NOPE") is None


# ── G4: Atlas виден ─────────────────────────────────────────────────────────────
class TestAtlasVisibility:
    def test_base_entrypoint_is_recognised(self):
        """50 из 81 ликвидации 02.09 ($31 457.88 = 98.6% премии) вошли через этот
        роутер, а `is_atlas` оставался 0: сравнение шло с арбитрумовским адресом."""
        from analysis.liquidation_call_monitor import is_atlas_capture
        base_ep = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
        assert is_atlas_capture("0x39B1bC83", base_ep, "0x4317ca01aa") is True
        assert is_atlas_capture("0x39B1bC83", base_ep.upper(), None) is True
        assert is_atlas_capture(None, config.ATLAS_ENTRYPOINT, None) is True
        assert is_atlas_capture("0xdeadbeef", "0xsomewhere", "0xdeadbeef") is False

    def test_metacall_selector_still_catches_unknown_solvers(self):
        from analysis.liquidation_call_monitor import is_atlas_capture
        assert is_atlas_capture("0xnew_solver", "0xunknown_router",
                                "0x4317ca01" + "00" * 32) is True

    def test_missed_row_carries_router_solver_and_atlas_flag(self, monkeypatch):
        """`competitor` = роутер (кто вошёл в Morpho), `solver` = caller из лога.
        До фикса писался только caller — и монополия Atlas выглядела как 18 ботов."""
        import services.morpho_discovery as md
        rows: list = []
        monkeypatch.setattr(md.db, "insert_missed_liquidation", lambda d: rows.append(d))
        monkeypatch.setattr(md, "_MISSED_ENABLED", True, raising=False)
        monkeypatch.setattr(md, "_our_addresses", lambda: set())
        monkeypatch.setattr(md, "get_cold_w3", lambda: object())
        monkeypatch.setattr(md, "_market_params_any",
                            lambda mid, w3: {"loanToken": "0x" + "11" * 20,
                                             "collateralToken": "0x" + "22" * 20,
                                             "lltv_wad": int(0.86e18)})
        monkeypatch.setattr(md, "_token_meta_for",
                            lambda addr, w3: ("USDC", 6) if addr.endswith("11" * 4)
                            else ("cbXRP", 18))
        monkeypatch.setattr(md._fetcher_mod, "_loan_price_usd", lambda s: 1.0)
        monkeypatch.setattr(md, "_tx_router_info",
                            lambda w3, h, c: ("0x583dCfeF0d240DC80753F0F0b26513FEE27d9b77",
                                              True, 0.0057))
        solver = "0xD12810B19b596347a3AfaC206D3ca65D08594B3f"
        # topics приходят из web3 как HexBytes — _topic_addr работает с байтами.
        log = {
            "topics": [bytes(32),
                       bytes.fromhex("ab" * 32),
                       bytes(12) + bytes.fromhex(solver[2:]),
                       bytes(12) + bytes.fromhex("cc" * 20)],
            "data": (2000 * 10 ** 6).to_bytes(32, "big"),
            "blockNumber": 50774916,
            "transactionHash": "0x" + "ff" * 32,
        }
        md._missed_logged.clear()
        written = md._record_missed_liquidations([log])
        assert written == 1
        row = rows[0]
        assert row["is_atlas"] == 1
        assert row["competitor"].lower().startswith("0x583dcfef")
        assert row["solver"].lower() == solver.lower()
        assert row["competitor_gas_gwei"] == 0.0057

    def test_tx_lookup_is_deduped_by_hash(self, monkeypatch):
        """Atlas кладёт до 10 ликвидаций в одну tx (02.09, idx=28) — один eth_getTx
        на десяток строк, а не десять."""
        import services.morpho_discovery as md
        n_calls = {"n": 0}

        class _W3:
            class eth:
                @staticmethod
                def get_transaction(h):
                    n_calls["n"] += 1
                    return {"to": "0x583dcfef0d240dc80753f0f0b26513fee27d9b77",
                            "gasPrice": 5_700_000, "input": "0x4317ca01"}

        monkeypatch.setattr(md, "_acquire_proto_slot", lambda: None)
        cache: dict = {}
        for _ in range(10):
            router, is_atlas, gwei = md._tx_router_info(_W3(), "0x" + "ab" * 32, cache)
        assert n_calls["n"] == 1
        assert is_atlas is True

    def test_tx_lookup_failure_is_not_fatal(self, monkeypatch):
        import services.morpho_discovery as md
        monkeypatch.setattr(md, "_acquire_proto_slot", lambda: None)

        class _Bad:
            class eth:
                @staticmethod
                def get_transaction(h):
                    raise RuntimeError("429")

        assert md._tx_router_info(_Bad(), "0xabc", {}) == (None, False, None)
        assert md._tx_router_info(None, "", {}) == (None, False, None)


# ── G5: ставка не переплачивает и не упирает потолок сделки ──────────────────────
class TestFeeClamp:
    def test_clamp_lets_a_thin_operator_sign_the_expensive_shot(self):
        """tx №3 02.09 на $29.68 не ушла: `insufficient funds` на 0.0004 ETH."""
        import cache.gas_cache as gc
        gl = config.MORPHO_GAS_LIMIT
        bal = int(0.0004 * 1e18)
        rich = {"maxFeePerGas": int(5e9), "maxPriorityFeePerGas": int(4.9e9)}
        out = gc.clamp_fee_to_balance(rich, gl, bal)
        assert out["maxFeePerGas"] * gl <= bal
        assert out["maxPriorityFeePerGas"] >= config.GAS_TIP_FLOOR_WEI

    def test_clamp_never_returns_an_unsignable_field(self):
        """Маркер подрезки не должен попадать в dict — он идёт прямо в
        sign_transaction, и лишний ключ там = ошибка подписи."""
        import cache.gas_cache as gc
        out = gc.clamp_fee_to_balance({"maxFeePerGas": int(5e9),
                                       "maxPriorityFeePerGas": int(4.9e9)},
                                      config.MORPHO_GAS_LIMIT, int(0.0004 * 1e18))
        assert set(out) == {"maxFeePerGas", "maxPriorityFeePerGas"}
        assert gc.get_clamp_stats()["count"] >= 1

    def test_unknown_balance_is_fail_open(self):
        """Не знать баланс и поэтому НЕ выстрелить было бы хуже, чем выстрелить дорого."""
        import cache.gas_cache as gc
        fee = {"maxFeePerGas": int(5e9), "maxPriorityFeePerGas": int(4.9e9)}
        assert gc.clamp_fee_to_balance(dict(fee), config.MORPHO_GAS_LIMIT, 0) == fee

    def test_legacy_path_is_untouched(self):
        import cache.gas_cache as gc
        fee = {"gasPrice": int(1e9)}
        assert gc.clamp_fee_to_balance(dict(fee), config.MORPHO_GAS_LIMIT, 1) == fee

    def test_operator_balance_cache_roundtrip_and_expiry(self):
        import cache.operator_pool as op
        addr = "0xEdbd00e5" + "00" * 16
        op.set_balance_wei(addr, int(0.0004 * 1e18))
        assert op.get_balance_wei(addr) == int(0.0004 * 1e18)
        assert op.get_balance_wei(addr.upper()) == int(0.0004 * 1e18)
        op.set_balance_wei(addr, int(0.0004 * 1e18), ts=time.time() - 10_000)
        assert op.get_balance_wei(addr, max_age_sec=100.0) == 0     # протух → нет ограничения
        assert op.get_balance_wei("0xunknown") == 0


# ── G6: приоритет допуска по размеру позиции ────────────────────────────────────
class TestAdmissionPriority:
    def _mod(self, monkeypatch, universe, sizes, seen):
        import workers.morpho_scan_worker as sw
        monkeypatch.setattr(sw, "_scoping_map", lambda: {"m1": set(universe)})
        monkeypatch.setattr(sw, "_published", {}, raising=False)
        sw._adm_seen.clear()
        sw._adm_seen.update(seen)
        sw._adm_size.clear()
        sw._adm_size.update(sizes)
        return sw

    def test_big_position_jumps_the_49_minute_queue(self, monkeypatch):
        """02.09: 31 из 44 пропусков — `mapped_not_watchlisted`, включая $3 398 и $842,
        при adm_queue=52539 и полном обходе ≈49 мин."""
        now = time.time()
        universe = [f"0x{i:040x}" for i in range(2000)]
        big = universe[1500]
        sizes = {big: (3398.0, 1.05)}
        # big просканирован недавно (в самом хвосте очереди по возрасту), остальные — давно
        seen = {a: now - 3600.0 for a in universe}
        seen[big] = now - 60.0
        sw = self._mod(monkeypatch, universe, sizes, seen)
        sl = sw._admission_slice(now)
        assert big in sl, "крупная позиция обязана попасть в срез вне очереди по возрасту"
        assert sw._stats["adm_by_size"] >= 1

    def test_coverage_lane_still_takes_the_oldest(self, monkeypatch):
        now = time.time()
        universe = [f"0x{i:040x}" for i in range(1000)]
        oldest = universe[7]
        seen = {a: now - 10.0 for a in universe}
        seen[oldest] = now - 99_999.0
        sw = self._mod(monkeypatch, universe, seen=seen, sizes={})
        sl = sw._admission_slice(now)
        assert oldest in sl
        assert sw._stats["adm_by_size"] == 0

    def test_dust_and_healthy_positions_do_not_get_priority(self, monkeypatch):
        now = time.time()
        universe = [f"0x{i:040x}" for i in range(1000)]
        dust, healthy = universe[10], universe[11]
        sizes = {dust: (5.0, 1.01), healthy: (50_000.0, 4.0)}
        sw = self._mod(monkeypatch, universe, sizes,
                       {a: now - 1.0 for a in universe})
        sw._admission_slice(now)
        assert sw._stats["adm_by_size"] == 0

    def test_cycle_estimate_counts_only_coverage_slots(self, monkeypatch):
        """Иначе `adm_cycle` в heartbeat врал бы ровно на долю приоритетной полосы."""
        now = time.time()
        universe = [f"0x{i:040x}" for i in range(5000)]
        sizes = {a: (5000.0, 1.05) for a in universe[:100]}
        sw = self._mod(monkeypatch, universe, sizes, {a: now - 3600.0 for a in universe})
        sw._stats["loop_sec"] = 5.0
        sw._admission_slice(now)
        cov = sw._ADMISSION_BATCH - sw._stats["adm_by_size"]
        assert sw._stats["adm_by_size"] > 0
        assert sw._stats["adm_cycle_sec"] == pytest.approx(
            (sw._stats["adm_pending"] / cov) * 5.0, rel=1e-6)


# ── G7: RPC_PROTOCOL_POOL — ~470 переключений по 429 в час ───────────────────────
class TestProtocolPoolAttribution:
    """Корень оказался не в самом пуле, а в АТРИБУЦИИ ошибок.

    `on_protocol_429` штрафовал `_providers[_idx]` — «кто сейчас активен», а не «кто
    ошибся». Confirm-цепочки ОБОИХ гейтов (`morpho_gate._get_confirm_fetchers`,
    `compound_gate:87`) строят фетчеры на СОБСТВЕННЫХ Web3 (preconf/Alchemy/base.org),
    а `confirm_liquidatable` / `is_liquidatable_now` на ошибке зовут эту же функцию.
    Воспроизведено локально до фикса: 19 «ошибок» одного чужого эндпоинта уводят в
    кулдаун все 19 провайдеров пула с `total_requests=0`, после чего
    `get_protocol_w3()` спит 30 с — внутри admission-скана.
    """

    @pytest.fixture(autouse=True)
    def _clean(self):
        import services.rpc_protocol_pool as pp
        for p in pp._providers:
            p.cooldown_until = 0.0
            p.errors = 0
            p.total_requests = 0
            p.total_errors = 0
        for k in ("foreign_errors", "unattributed_errors", "rotations", "all_cooled"):
            pp._health[k] = 0
        pp._health["all_cooled_wait_sec"] = 0.0
        yield

    def _err(self):
        return Exception("429 Client Error: Too Many Requests for url: "
                         "https://mainnet-preconf.base.org")

    def test_foreign_client_error_never_touches_the_pool(self):
        import services.rpc_protocol_pool as pp
        from web3 import Web3
        foreign = Web3(Web3.HTTPProvider("https://mainnet-preconf.base.org"))
        n = pp.get_provider_count()
        for _ in range(n + 5):
            assert pp.on_protocol_429(self._err(), foreign) is False
        assert all(p["available"] for p in pp.get_provider_status())
        assert pp.get_pool_health()["foreign_errors"] == n + 5
        assert pp.get_pool_health()["rotations"] == 0

    def test_error_is_charged_to_the_client_that_actually_failed(self):
        import services.rpc_protocol_pool as pp
        guilty = pp._providers[2]
        innocent = pp._providers[0]
        pp._idx = 0                       # активен другой — раньше штраф ушёл бы ему
        assert pp.on_protocol_429(self._err(), guilty.w3) is True
        assert not guilty.is_available
        assert innocent.is_available

    def test_cooldown_grows_with_consecutive_failures(self):
        """Плоские 60 с давали ровный цикл «отказ → 60 с → отказ» — те самые
        ~470 переключений в час круглосуточно, а не всплеск пролива."""
        import services.rpc_protocol_pool as pp
        p = pp._providers[2]
        seen = []
        for _ in range(3):
            pp.on_protocol_429(self._err(), p.w3)
            seen.append(round(p.cooldown_until - time.time()))
        assert seen[0] < seen[1] < seen[2]
        assert seen[2] <= config.PROTOCOL_POOL_MAX_COOLDOWN_SEC
        p.mark_ok()
        assert p.errors == 0 and p.is_available

    def test_cooldown_is_capped(self):
        import services.rpc_protocol_pool as pp
        p = pp._providers[2]
        for _ in range(40):
            pp.on_protocol_429(self._err(), p.w3)
        assert (p.cooldown_until - time.time()) <= config.PROTOCOL_POOL_MAX_COOLDOWN_SEC + 1

    def test_load_is_spread_over_the_head_of_the_list(self):
        """Раньше поиск ВСЕГДА шёл от индекса 0 — весь бюджет 3 req/s круглосуточно
        приходился на одного free-провайдера."""
        import services.rpc_protocol_pool as pp
        from services import rpc_tiers
        k = config.PROTOCOL_POOL_SPREAD_N
        if rpc_tiers.enabled():
            # KT (02.11): голова — первые _KT_SPREAD_N бесключевых (не base.org)
            k = min(pp._KT_SPREAD_N, sum(1 for p in pp._providers if rpc_tiers.tier(p.url) == 0))
        for _ in range(k * 3):
            pp.get_protocol_w3()
        used = [p for p in pp.get_provider_status() if p["total_requests"]]
        assert len(used) == k
        assert all(rpc_tiers.tier(p.url) == 0 for p in pp._providers if p.total_requests) or not rpc_tiers.enabled()
        assert all(p["total_requests"] == 3 for p in used)

    def test_spread_skips_cooled_providers(self):
        import services.rpc_protocol_pool as pp
        pp._providers[0].cooldown_until = time.time() + 60
        for _ in range(8):
            pp.get_protocol_w3()
        assert pp.get_provider_status()[0]["total_requests"] == 0

    def test_all_cooled_wait_is_bounded(self, monkeypatch):
        """Сон живёт ВНУТРИ admission-скана и напрямую растягивает цикл допуска
        (adm_lag=3067s, cycle≈49m в heartbeat пролива). 30 с было слишком много."""
        import services.rpc_protocol_pool as pp
        assert config.PROTOCOL_POOL_ALL_COOLED_MAX_WAIT <= 10.0
        monkeypatch.setattr(pp, "_ALL_COOLED_MAX_WAIT", 0.3)
        for p in pp._providers:
            p.cooldown_until = time.time() + 3600
        t0 = time.time()
        pp.get_protocol_w3()
        waited = time.time() - t0
        assert waited <= 0.8, "сон обязан быть ограничен потолком, а не остатком кулдауна"
        assert pp.get_pool_health()["all_cooled"] == 1

    def test_error_series_decays_without_an_explicit_ok(self):
        """🔴 `mark_protocol_ok()` в ЭТОМ пуле не вызывает никто. Счётчик, который
        сбрасывается только успехом, рос бы монотонно, и за сутки КАЖДЫЙ провайдер
        уполз бы в потолочный кулдаун — это была бы регрессия хуже исходной."""
        import services.rpc_protocol_pool as pp
        p = pp._providers[3]
        for _ in range(4):
            pp.on_protocol_429(self._err(), p.w3)
        assert p.errors == 4
        # Тишина дольше окна → серия считается заново, кулдаун снова базовый.
        p.last_error_at = time.time() - (config.PROTOCOL_POOL_ERROR_WINDOW_SEC + 1)
        p.cooldown_until = 0.0
        pp.on_protocol_429(self._err(), p.w3)
        assert p.errors == 1
        assert (p.cooldown_until - time.time()) <= pp.COOLDOWN_SEC + 1

    def test_over_rate_limit_now_rotates(self):
        """-32016 «over rate limit» — ровно тот ответ бесплатного узла под нагрузкой
        (замер 01.09, зафиксирован в config.py) — в should_rotate не входил, то есть
        НАСТОЯЩИЙ rate-limit провайдера пула ротацию не вызывал."""
        import services.rpc_protocol_pool as pp
        p = pp._providers[1]
        assert pp.on_protocol_429(
            Exception("{'code': -32016, 'message': 'over rate limit'}"), p.w3) is True
        assert not p.is_available

    def test_unknown_error_still_does_not_rotate(self):
        import services.rpc_protocol_pool as pp
        p = pp._providers[1]
        assert pp.on_protocol_429(Exception("execution reverted: NotLiquidatable"), p.w3) is False
        assert p.is_available

    def test_every_protocol_pool_caller_passes_its_client(self):
        """Иначе фикс атрибуции работает наполовину: не переданный w3 = штраф по _idx."""
        import inspect
        import services.morpho_positions_fetcher as mpf
        import services.compound_positions_fetcher as cpf
        import services.morpho_discovery as md
        import workers.morpho_scan_worker as msw
        import workers.compound_scan_worker as csw
        for mod in (mpf, cpf, md, msw, csw):
            src = inspect.getsource(mod)
            for line in src.splitlines():
                s = line.strip()
                if s.startswith(("on_cold_429(", "_on_proto_429(", "on_protocol_429(")):
                    assert s.rstrip(")").count(",") >= 1, f"{mod.__name__}: {s}"


class TestConfirmSpread:
    """2026-09-04: бенч с Virginia на реальном payload'е confirm'а показал, что
    поодиночке узлы дают p50 10–30 мс, но всплеск на 8 параллельных (=
    MORPHO_PARALLEL_CANDIDATES) В ОДИН узел — max 341–443 мс, то есть ВЫШЕ
    MORPHO_CONFIRM_TIMEOUT_MS=250. Очередь создавали мы сами, посылая весь каскад
    во второе звено цепочки."""

    @pytest.fixture
    def chain(self, monkeypatch):
        import workers.morpho_gate as mg

        class _F:
            def __init__(self, name):
                self.name = name

            def confirm_liquidatable(self, borrower, record, block_tag=None):
                _F.used.append(self.name)
                return (None, None, None)

        _F.used = []
        rows = [("preconf", _F("preconf"), "pending")] + [
            (n, _F(n), None) for n in
            ("Chainstack", "publicnode", "blastapi", "BlockPI", "Ankr", "base.org")]
        monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: rows)
        mg._preconf_cb.update({"errors": 0, "open_until": 0.0, "trips": 0})
        mg._rest_rr[0] = 0
        yield mg, _F
        # Счётчики ротации — модульное состояние: не вернув их, мы бы ломали порядок
        # в чужих тестах (именно так и всплыло).
        mg._rest_rr[0] = 0
        mg._preconf_rr[0] = 0
        mg._preconf_cb.update({"errors": 0, "open_until": 0.0, "trips": 0})

    def test_cascade_is_spread_over_several_endpoints(self, chain):
        mg, _F = chain
        seconds = []
        for _ in range(config.MORPHO_CONFIRM_SPREAD_N):
            _F.used = []
            mg._confirm_sync("0xabc", {})
            assert _F.used[0] == "preconf"
            seconds.append(_F.used[1])
        assert len(set(seconds)) == config.MORPHO_CONFIRM_SPREAD_N, \
            "каждый кандидат каскада обязан идти в СВОЙ узел, а не в общую очередь"

    def test_spread_stays_inside_the_measured_fast_head(self, chain):
        """base.org и Tenderly под этой нагрузкой отдают 429 — их уже едят cold- и
        oracle-пулы, в ротацию confirm'а они не входят."""
        mg, _F = chain
        seen = set()
        for _ in range(config.MORPHO_CONFIRM_SPREAD_N * 3):
            _F.used = []
            mg._confirm_sync("0xabc", {})
            seen.add(_F.used[1])
        assert "base.org" not in seen
        assert seen <= {"Chainstack", "publicnode", "blastapi", "BlockPI", "Ankr"}

    def test_spread_n_1_restores_previous_behaviour(self, chain, monkeypatch):
        mg, _F = chain
        monkeypatch.setattr(mg, "_CONFIRM_SPREAD_N", 1)
        mg._rest_rr[0] = 0
        seconds = []
        for _ in range(4):
            _F.used = []
            mg._confirm_sync("0xabc", {})
            seconds.append(_F.used[1])
        assert set(seconds) == {"Chainstack"}

    def test_preconf_head_still_goes_first(self, chain):
        """Раскладка не должна ломать доктрину «судим по preconf-состоянию»."""
        mg, _F = chain
        for _ in range(3):
            _F.used = []
            mg._confirm_sync("0xabc", {})
            assert _F.used[0] == "preconf"
