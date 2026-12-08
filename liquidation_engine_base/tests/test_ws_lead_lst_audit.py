"""Тесты фиксов аудита WS_LEAD_LST stuck (2026-06-11).

FIX-ROUND-NS:      update_oracle_price нормализует proxy roundId (phase<<64|round)
                   к aggregator-пространству — HTTP-poll/force_fetch больше не
                   отравляют монотонный guard и не убивают WS/getLogs/sentinel записи.
FIX-WETH-LST-SYNC: confirm_weth_derived_round_seen() синкает round_seen composite LST
                   при любом подтверждении WETH-раунда; confirmed_price = ratio × WETH.

См. docs/fixes/2026-06-11_WS_LEAD_LST_STUCK_AUDIT.md
"""
import time

import pytest

from cache import price_cache as pc


WETH_AGG_ROUND = 161338                      # aggregator namespace (WS/getLogs/sentinel)
WETH_PROXY_ROUND = (2 << 64) | WETH_AGG_ROUND  # proxy namespace (HTTP latestRoundData)


@pytest.fixture
def clean_asset():
    """Сброс состояния price_cache для актива + restore после теста."""
    saved = {}

    def _reset(asset):
        saved[asset] = (
            pc.oracle_price_cache.get(asset, 0.0),
            pc._oracle_round_id.get(asset, 0),
            pc._oracle_updated_ts.get(asset, 0.0),
            pc._onchain_round_seen_ts.get(asset, 0.0),
            pc._last_http_confirmed_price.get(asset, 0.0),
        )
        pc.oracle_price_cache[asset] = 0.0
        pc._oracle_round_id[asset] = 0
        pc._oracle_updated_ts[asset] = 0.0
        pc._onchain_round_seen_ts[asset] = 0.0
        pc._last_http_confirmed_price[asset] = 0.0
        return asset

    yield _reset
    for asset, vals in saved.items():
        (pc.oracle_price_cache[asset], pc._oracle_round_id[asset],
         pc._oracle_updated_ts[asset], pc._onchain_round_seen_ts[asset],
         pc._last_http_confirmed_price[asset]) = vals


class TestRoundNamespaceFix:
    """FIX-ROUND-NS: смешение proxy/aggregator roundId."""

    def test_proxy_round_does_not_poison_aggregator_writes(self, clean_asset):
        """Инцидент 16:07:15: force_fetch WBTC записал proxy round 3.7e19 →
        следующий [ORACLE_TX] round=116393 (aggregator) молча отвергался."""
        a = clean_asset("WETH")
        # HTTP-poll/force_fetch пишет proxy round (phase 2)
        assert pc.update_oracle_price(a, 1641.0, round_id=WETH_PROXY_ROUND) is True
        # WS/getLogs приносит СЛЕДУЮЩИЙ aggregator round — обязан приниматься
        assert pc.update_oracle_price(a, 1644.0, round_id=WETH_AGG_ROUND + 1) is True
        assert pc.oracle_price_cache[a] == 1644.0

    def test_stale_aggregator_round_still_rejected(self, clean_asset):
        """Монотонный guard сохраняется: откат на единицы раундов = stale write."""
        a = clean_asset("WETH")
        assert pc.update_oracle_price(a, 1644.0, round_id=WETH_AGG_ROUND + 1) is True
        # HTTP poll вернул предыдущий раунд (proxy-вид) — отвергнуть
        assert pc.update_oracle_price(a, 1641.0, round_id=WETH_PROXY_ROUND) is False
        # Дубль того же раунда (WS второго соединения) — отвергнуть
        assert pc.update_oracle_price(a, 1644.0, round_id=WETH_AGG_ROUND + 1) is False
        assert pc.oracle_price_cache[a] == 1644.0

    def test_aggregator_upgrade_reset_accepted(self, clean_asset):
        """Phase bump (апгрейд агрегатора) сбрасывает раунды к ~1 — большой
        откат назад принимается как reset, иначе фид замолчал бы навсегда.
        FIX-STALE-RPC: reset требует свежий on-chain updatedAt."""
        a = clean_asset("WETH")
        assert pc.update_oracle_price(a, 1644.0, round_id=WETH_AGG_ROUND) is True
        assert pc.update_oracle_price(a, 1650.0, round_id=5, updated_at=time.time()) is True
        assert pc.oracle_price_cache[a] == 1650.0
        # после reset обычная монотонность продолжается
        assert pc.update_oracle_price(a, 1651.0, round_id=6) is True
        assert pc.update_oracle_price(a, 1649.0, round_id=5) is False

    def test_stale_rpc_replica_reset_rejected(self, clean_asset):
        """FIX-STALE-RPC (инцидент 2026-07-18 17:27): замороженная реплика Alchemy
        вернула round 17-дневной давности (WETH $1581.85, gap 11 490 ≥ 10 000) —
        раньше проходил как «апгрейд агрегатора». Теперь: без updated_at или со
        старым updated_at reset отвергается; кэш не отравлен."""
        a = clean_asset("WETH")
        assert pc.update_oracle_price(a, 1842.48, round_id=187325, updated_at=time.time()) is True
        # 1) древний round без updated_at (WS/calldata пути) — reject
        assert pc.update_oracle_price(a, 1581.85, round_id=175835) is False
        # 2) древний round с его настоящим updatedAt (17 дней) — reject
        stale_ts = time.time() - 17 * 86400
        assert pc.update_oracle_price(a, 1581.85, round_id=175835, updated_at=stale_ts) is False
        assert pc.oracle_price_cache[a] == 1842.48
        # 3) живой следующий раунд после отбитой атаки принимается
        assert pc.update_oracle_price(a, 1843.59, round_id=187326) is True


class TestConfirmWethDerivedRoundSeen:
    """FIX-WETH-LST-SYNC: единый синк LST round_seen при подтверждении WETH."""

    RATIOS = {"wstETH": 1.21, "rETH": 1.14, "weETH": 1.07}

    @pytest.fixture(autouse=True)
    def _ratio_getter(self):
        saved = pc._lst_ratio_getter
        pc.register_lst_ratio_getter(lambda s: self.RATIOS.get(s, 0.0))
        yield
        pc._lst_ratio_getter = saved

    def test_incident_scenario_lead_resets(self, clean_asset):
        """Сценарий 16:07:30: t_ws(LST) бампнут на 38.6s позже t_chain →
        lead застрял >1000ms; подтверждение WETH обязано сбросить его в 0."""
        now = time.time()
        for s in pc._LST_COMPOSITE_SYMBOLS:
            clean_asset(s)
            pc.oracle_price_cache[s] = 1990.0
            pc._onchain_round_seen_ts[s] = now - 38.6   # последний WETH-раунд
            pc._oracle_updated_ts[s] = now              # HTTP-poll пересчёт composite
            assert pc.get_ws_lead_ms(s) > 1000.0

        pc.confirm_weth_derived_round_seen(1644.6895)

        for s in pc._LST_COMPOSITE_SYMBOLS:
            assert pc.get_ws_lead_ms(s) == 0.0

    def test_confirmed_price_is_ratio_times_confirmed_weth(self, clean_asset):
        """P2: Gate 12b получает ratio × подтверждённый WETH, а не pending composite."""
        for s in pc._LST_COMPOSITE_SYMBOLS:
            clean_asset(s)
            pc.oracle_price_cache[s] = 9999.0  # pending-загрязнённый composite
            pc._oracle_updated_ts[s] = time.time()

        pc.confirm_weth_derived_round_seen(1650.0)

        for s in pc._LST_COMPOSITE_SYMBOLS:
            expected = self.RATIOS[s] * 1650.0
            assert pc.get_last_http_confirmed_oracle_price(s) == pytest.approx(expected)

    def test_fallback_to_cached_composite_without_ratio(self, clean_asset):
        """Ratio ещё не засеян (старт) → прежнее поведение: кэшевый composite."""
        pc.register_lst_ratio_getter(lambda s: 0.0)
        s = clean_asset("weETH")
        pc.oracle_price_cache[s] = 1764.5
        pc._oracle_updated_ts[s] = time.time()

        pc.confirm_weth_derived_round_seen(1650.0)

        assert pc.get_last_http_confirmed_oracle_price(s) == pytest.approx(1764.5)
        assert pc.get_ws_lead_ms(s) == 0.0

    def test_zero_weth_price_is_noop(self, clean_asset):
        s = clean_asset("wstETH")
        pc._oracle_updated_ts[s] = time.time()
        pc._onchain_round_seen_ts[s] = time.time() - 40.0
        pc.confirm_weth_derived_round_seen(0.0)
        assert pc.get_ws_lead_ms(s) > 1000.0  # ничего не синкнуто
