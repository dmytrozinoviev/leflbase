"""
Тесты фиксов аудита SENTINEL_LAG (2026-06-11).

Покрытие:
  P0-2  — _poll_receipt_for_oracle: TransactionNotFound = полл дальше,
          транспортная ошибка пробрасывается (ротация у вызывающего)
  P1-4  — set_oracle_pending(fallback=True) / is_oracle_pending_fallback
  P1-5  — дедуп сообщений фида (перенесён на flashblocks_feed._is_duplicate,
          2026-08-11: sequencer_feed удалён вместе с Arbitrum-протоколом)
  P2-8  — receipt.status == 0 → committed=False (getLogs fallback)
"""

import asyncio

import pytest

from cache.price_cache import (
    set_oracle_pending,
    is_oracle_pending,
    is_oracle_pending_fallback,
    clear_oracle_pending,
)
from services.flashblocks_feed import _is_duplicate, _seen, _seen_lock
from workers.sniper_oracle import _poll_receipt_for_oracle


# ── P1-4: fallback flag в oracle pending ─────────────────────────────────────

class TestFallbackPendingFlag:
    def teardown_method(self):
        clear_oracle_pending("TESTASSET")

    def test_fallback_set_and_read(self):
        set_oracle_pending("TESTASSET", ttl=8.0, fallback=True)
        assert is_oracle_pending("TESTASSET")
        assert is_oracle_pending_fallback("TESTASSET")

    def test_authoritative_clears_fallback(self):
        set_oracle_pending("TESTASSET", ttl=8.0, fallback=True)
        set_oracle_pending("TESTASSET")          # authoritative (decoded/direct)
        assert is_oracle_pending("TESTASSET")
        assert not is_oracle_pending_fallback("TESTASSET")

    def test_clear_removes_fallback(self):
        set_oracle_pending("TESTASSET", ttl=8.0, fallback=True)
        clear_oracle_pending("TESTASSET")
        assert not is_oracle_pending("TESTASSET")
        assert not is_oracle_pending_fallback("TESTASSET")

    def test_default_not_fallback(self):
        set_oracle_pending("TESTASSET")
        assert not is_oracle_pending_fallback("TESTASSET")


# ── P1-5: дедуп сообщений фида ───────────────────────────────────────────────

class TestFeedMsgDedup:
    """Дедуп теперь защищает от другого повтора: pending-вид кумулятивен, один и тот
    же лог возвращается каждым поллом до запечатывания блока (~10 раз при каданс 200ms)."""

    def setup_method(self):
        with _seen_lock:
            _seen.clear()

    def test_first_seen_not_duplicate(self):
        assert not _is_duplicate(("oracle", "0xaggr", 12345))

    def test_second_seen_is_duplicate(self):
        key = ("oracle", "0xaggr", 12345)
        assert not _is_duplicate(key)
        assert _is_duplicate(key)      # следующий полл того же незапечатанного блока
        assert _is_duplicate(key)      # и ещё один

    def test_distinct_keys_independent(self):
        assert not _is_duplicate(("oracle", "0xaggr", 1))
        assert not _is_duplicate(("oracle", "0xaggr", 2))
        assert _is_duplicate(("oracle", "0xaggr", 1))

    def test_liq_and_oracle_namespaces_independent(self):
        assert not _is_duplicate(("oracle", "0xa", 7))
        assert not _is_duplicate(("liq", "0xa", 7))


# ── P0-2 / P2-8: receipt path error semantics ────────────────────────────────

_AGG = "0x" + "ab" * 20


class _W3Stub:
    """Минимальный стаб AsyncWeb3: eth.get_transaction_receipt = заданная корутина."""
    class _Eth:
        def __init__(self, fn):
            self._fn = fn

        async def get_transaction_receipt(self, tx_hash):
            return await self._fn(tx_hash)

    def __init__(self, fn):
        self.eth = self._Eth(fn)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestReceiptPathErrors:
    def test_tx_not_found_keeps_polling(self):
        """P0-2: TransactionNotFound — нормальный полл, committed=None."""
        from web3.exceptions import TransactionNotFound

        async def _raise_not_found(tx_hash):
            raise TransactionNotFound(tx_hash)

        r, v, committed = _run(
            _poll_receipt_for_oracle(_W3Stub(_raise_not_found), "0x" + "11" * 32, _AGG, False)
        )
        assert (r, v, committed) == (None, None, None)

    def test_transport_error_raises(self):
        """P0-2: 429/timeout пробрасывается — вызывающий ротирует URL."""

        async def _raise_429(tx_hash):
            raise Exception("429, message='Too Many Requests'")

        with pytest.raises(Exception, match="429"):
            _run(
                _poll_receipt_for_oracle(_W3Stub(_raise_429), "0x" + "11" * 32, _AGG, False)
            )

    def test_reverted_transmit_falls_back(self):
        """P2-8: receipt.status=0 (stale report конкурента) → committed=False."""

        async def _reverted(tx_hash):
            return {"status": 0, "logs": []}

        r, v, committed = _run(
            _poll_receipt_for_oracle(_W3Stub(_reverted), "0x" + "11" * 32, _AGG, False)
        )
        assert (r, v, committed) == (None, None, False)

    def test_success_receipt_no_matching_log(self):
        """Receipt есть, status=1, но логов нашего агрегатора нет → committed=False."""

        async def _ok_no_logs(tx_hash):
            return {"status": 1, "logs": []}

        r, v, committed = _run(
            _poll_receipt_for_oracle(_W3Stub(_ok_no_logs), "0x" + "11" * 32, _AGG, False)
        )
        assert (r, v, committed) == (None, None, False)

    def test_success_receipt_with_answer_updated(self):
        """Receipt со здоровым AnswerUpdated → round/price/committed=True."""
        from workers.sniper_oracle import _ANSWER_UPDATED_TOPIC

        raw_price = 62848_19170000          # 62848.1917 * 1e8
        round_id = 161271

        async def _ok(tx_hash):
            return {
                "status": 1,
                "logs": [{
                    "address": _AGG,
                    "topics": [
                        _ANSWER_UPDATED_TOPIC,
                        hex(raw_price),
                        hex(round_id),
                    ],
                }],
            }

        r, v, committed = _run(
            _poll_receipt_for_oracle(_W3Stub(_ok), "0x" + "11" * 32, _AGG, False)
        )
        assert committed is True
        assert r == round_id
        assert v == pytest.approx(62848.1917)
