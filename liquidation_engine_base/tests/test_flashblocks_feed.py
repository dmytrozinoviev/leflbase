"""
Тесты Base-фида предподтверждений (Phase 6 подсессия 2/2, 2026-08-11).

Покрытие:
  1. AnswerUpdated из flashblock'а взводит oracle-pending + pending price + keeper hash
     (и НЕ трогает подтверждённую oracle-цену — preconf не финален).
  2. Дедуп: кумулятивный pending-вид отдаёт один и тот же лог каждым поллом.
  3. Логи чужих ликвидаций разбираются в адрес заёмщика для всех трёх протоколов.
  4. Реестр наших broadcast'ов: регистрация/снятие и обнаружение в preconf-блоке.
  5. Каданс: armed при наличии presign/наших tx в полёте, иначе idle.
"""

import time
from unittest.mock import patch

import pytest

import services.flashblocks_feed as fb
from cache.price_cache import (
    is_oracle_pending,
    get_oracle_pending_price,
    get_oracle_pending_keeper_hash,
    get_oracle_price,
    clear_oracle_pending,
    clear_oracle_pending_price,
)

_AGG = "0x" + "ab" * 20
_MAP = {_AGG: "WETH"}


def _topic_int(v: int) -> str:
    return "0x" + format(v & (2 ** 256 - 1), "064x")


def _answer_log(price_1e8: int, round_id: int, tx="0x" + "cd" * 32) -> dict:
    return {
        "address": _AGG,
        "blockNumber": "0x2f8852b",
        "transactionHash": tx,
        "topics": [fb._T_ANSWER_UPDATED, _topic_int(price_1e8), _topic_int(round_id)],
        "data": "0x",
    }


@pytest.fixture(autouse=True)
def _clean():
    with fb._seen_lock:
        fb._seen.clear()
    fb._watch_cache.clear()
    with fb._PENDING_TX_LOCK:
        fb._PENDING_TX.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    yield
    clear_oracle_pending("WETH")
    clear_oracle_pending_price("WETH")


class TestOracleArming:
    def test_answer_updated_arms_pending_without_confirming(self):
        before = get_oracle_price("WETH")
        fb._handle_answer_updated(_answer_log(186_217_000_000, 73538), _MAP)

        assert is_oracle_pending("WETH")
        assert get_oracle_pending_price("WETH") == pytest.approx(1862.17)
        assert get_oracle_pending_keeper_hash("WETH") == "0x" + "cd" * 32
        # Preconfirmation must never move the confirmed oracle price — that stays with
        # the sealed-block path (Gate-12b discipline).
        assert get_oracle_price("WETH") == before

    def test_unknown_aggregator_is_counted_not_armed(self):
        log = _answer_log(186_217_000_000, 1)
        log["address"] = "0x" + "ff" * 20
        fb._handle_answer_updated(log, _MAP)
        assert not is_oracle_pending("WETH")

    def test_negative_or_zero_price_ignored(self):
        fb._handle_answer_updated(_answer_log(0, 42), _MAP)
        assert not is_oracle_pending("WETH")

    def test_same_round_processed_once(self):
        fb._handle_answer_updated(_answer_log(186_217_000_000, 73538), _MAP)
        clear_oracle_pending("WETH")
        # The pending view is cumulative: the identical log comes back on every poll
        # until the block seals. The second delivery must not re-arm.
        fb._handle_answer_updated(_answer_log(186_217_000_000, 73538), _MAP)
        assert not is_oracle_pending("WETH")


class TestCompetitorDetection:
    @pytest.mark.parametrize("topic0,idx", [
        (fb._T_AAVE_LIQ, 3),
        (fb._T_MORPHO_LIQ, 3),
        (fb._T_COMET_ABSORB, 2),
    ])
    def test_borrower_extracted_per_protocol(self, topic0, idx):
        borrower = "0x" + "1a" * 20
        topics = [topic0] + [_topic_int(0)] * 3
        topics[idx] = "0x" + "00" * 12 + borrower[2:]
        fb._handle_liquidation({
            "address": "0xpool", "blockNumber": "0x1",
            "transactionHash": "0x" + "ee" * 32, "topics": topics,
        }, topic0)
        assert fb.is_preconf_liquidated(borrower)
        assert fb.is_preconf_liquidated(borrower.upper())   # case-insensitive

    def test_unknown_borrower_not_flagged(self):
        assert not fb.is_preconf_liquidated("0x" + "99" * 20)

    def test_sighting_expires(self):
        borrower = "0x" + "2b" * 20
        with fb._preconf_liq_lock:
            fb._preconf_liq[borrower] = (time.time() - fb._PRECONF_LIQ_TTL - 1, "aave")
        assert not fb.is_preconf_liquidated(borrower)


class TestOwnTxRegistry:
    def test_register_and_deregister(self):
        fb.register_pending_tx("0xAbC", time.time())
        assert "0xabc" in fb._pending_tx_snapshot()
        fb.deregister_pending_tx("0xABC")
        assert not fb._pending_tx_snapshot()

    def test_expired_entries_pruned_on_register(self):
        with fb._PENDING_TX_LOCK:
            fb._PENDING_TX["0xold"] = time.time() - fb._PENDING_TX_TTL - 5
        fb.register_pending_tx("0xnew", time.time())
        snap = fb._pending_tx_snapshot()
        assert "0xold" not in snap and "0xnew" in snap

    def test_own_tx_seen_in_preconf_block_is_measured_and_cleared(self):
        tx = "0x" + "77" * 32
        fb.register_pending_tx(tx, time.time() - 0.5)
        with patch.object(fb, "_rpc", return_value={
            "number": "0x10", "transactions": [tx],
        }):
            fb._check_own_tx(session=None)
        assert not fb._pending_tx_snapshot()
        assert fb.get_feed_stats()["own_tx_lead_ms_last"] >= 0

    def test_no_registered_tx_means_no_rpc_call(self):
        with patch.object(fb, "_rpc", side_effect=AssertionError("must not poll")):
            fb._check_own_tx(session=None)


class TestCadence:
    def test_armed_when_our_tx_in_flight(self):
        fb.register_pending_tx("0xdead", time.time())
        assert fb._is_armed()

    def test_armed_when_something_is_presigned(self):
        with patch("cache.presigned_tx_cache.size", return_value=3):
            assert fb._is_armed()

    def test_idle_when_nothing_to_fire(self):
        with patch("cache.presigned_tx_cache.size", return_value=0):
            assert not fb._is_armed()


class TestWsComplement:
    """newFlashblocks WS push — own-tx signal only (Phase 6.5, 2026-08-11)."""

    def _frame(self, hashes: list[str], number: str = "0x10") -> str:
        import json
        return json.dumps({
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {"subscription": "0xsub", "result": {
                "number": number,
                "transactions": [{"hash": h} for h in hashes],
            }},
        })

    def test_own_tx_in_ws_frame_is_measured_and_cleared(self):
        tx = "0x" + "88" * 32
        before = fb.get_feed_stats()["own_tx_preconf_ws"]
        fb.register_pending_tx(tx, time.time() - 0.3)
        fb._handle_ws_frame(self._frame([tx, "0x" + "99" * 32]))
        assert not fb._pending_tx_snapshot()
        stats = fb.get_feed_stats()
        assert stats["own_tx_preconf_ws"] == before + 1
        assert stats["own_tx_lead_ms_last"] >= 0

    def test_no_matching_hash_leaves_pending_untouched(self):
        tx = "0x" + "aa" * 32
        fb.register_pending_tx(tx, time.time())
        fb._handle_ws_frame(self._frame(["0x" + "bb" * 32]))
        assert tx in fb._pending_tx_snapshot()

    def test_no_registered_tx_is_a_noop(self):
        # Must not raise even with a populated frame and nothing pending.
        fb._handle_ws_frame(self._frame(["0x" + "cc" * 32]))

    def test_malformed_frame_does_not_raise(self):
        fb._handle_ws_frame("not json")
        fb._handle_ws_frame("{}")
        fb._handle_ws_frame('{"params": {}}')

    def test_ws_worker_noop_without_url(self, capsys):
        import config
        with patch.object(config, "RPC_FLASHBLOCKS_PRECONF_WS", ""):
            fb.flashblocks_ws_worker()
        assert "disabled" in capsys.readouterr().out


class TestWatchSet:
    def test_watch_addresses_cover_aggregators_and_all_protocols(self):
        import config
        addrs = fb._watch_addresses(_MAP)
        assert _AGG in addrs
        assert config.AAVE_POOL_ADDRESS.lower() in addrs
        assert config.MORPHO_BLUE_ADDRESS.lower() in addrs
        from services.compound_positions_fetcher import COMPOUND_MARKETS
        for m in COMPOUND_MARKETS.values():
            assert m["comet_address"].lower() in addrs

    def test_topics_are_0x_prefixed_lowercase(self):
        # web3 7.x HexBytes.hex() drops the prefix — a bare hash would silently match
        # nothing in an eth_getLogs topic filter.
        for t in (fb._T_ANSWER_UPDATED, fb._T_AAVE_LIQ,
                  fb._T_MORPHO_LIQ, fb._T_COMET_ABSORB):
            assert t.startswith("0x") and t == t.lower() and len(t) == 66
