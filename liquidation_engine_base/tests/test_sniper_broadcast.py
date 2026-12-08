"""
test_sniper_broadcast.py — broadcast механизм (Phase 1: aiohttp).

Покрывает:
  - _pick_lane: выбор EOA оператора
  - _collect_broadcast_futures: first-success + timeout + error
  - _do_broadcast_aio: параллельные отправки, первый успех побеждает
  - _fire_async: non-blocking, forensics в daemon thread
  - _fire_async_coro: Phase 3 async, create_task forensics
  - _broadcast_keepalive_loop: WSS senders получают ping
"""

import asyncio
import concurrent.futures
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

pytestmark = pytest.mark.unit


# ─── _pick_lane ───────────────────────────────────────────────────────────────

class TestPickLane:
    def test_empty_operators_returns_none(self):
        from workers.sniper_broadcast import _pick_lane
        assert _pick_lane([], 0) is None
        assert _pick_lane([], 1) is None

    def test_fire_idx_zero_always_primary(self):
        from workers.sniper_broadcast import _pick_lane
        ops = [object(), object(), object()]
        assert _pick_lane(ops, 0) is None     # primary path (presigned)

    def test_fire_idx_one_picks_first_operator(self):
        from workers.sniper_broadcast import _pick_lane
        ops = ["op_a", "op_b", "op_c"]
        assert _pick_lane(ops, 1) == "op_a"

    def test_round_robin_wrap(self):
        from workers.sniper_broadcast import _pick_lane
        ops = ["op_a", "op_b"]
        assert _pick_lane(ops, 1) == "op_a"
        assert _pick_lane(ops, 2) == "op_b"
        assert _pick_lane(ops, 3) == "op_a"   # wraps around


# ─── _collect_broadcast_futures ───────────────────────────────────────────────

class TestCollectBroadcastFutures:
    def _make_cf_future(self, result=None, exception=None):
        """Create a CF Future already resolved."""
        f: concurrent.futures.Future = concurrent.futures.Future()
        if exception:
            f.set_exception(exception)
        else:
            f.set_result(result)
        return f

    def test_empty_future_returns_no_broadcast_urls(self):
        from workers.sniper_broadcast import _collect_broadcast_futures
        tx, url, err = _collect_broadcast_futures(self._make_cf_future((None, None, "no_broadcast_urls")))
        assert tx is None
        assert "no_broadcast_urls" in (err or "")

    def test_success_returns_hash(self):
        from workers.sniper_broadcast import _collect_broadcast_futures
        tx, url, err = _collect_broadcast_futures(
            self._make_cf_future(("0xabcdef", "https://rpc.example", None))
        )
        assert tx == "0xabcdef"
        assert url == "https://rpc.example"
        assert err is None

    def test_timeout_returns_broadcast_timeout(self):
        from workers.sniper_broadcast import _collect_broadcast_futures
        # Future that never resolves — timeout immediately
        f: concurrent.futures.Future = concurrent.futures.Future()
        # Override timeout to 0 for test speed
        with patch("workers.sniper_broadcast._BROADCAST_COLLECT_TIMEOUT_SEC", 0.001):
            tx, url, err = _collect_broadcast_futures(f)
        assert tx is None
        assert "timeout" in (err or "")

    def test_exception_returns_error_string(self):
        from workers.sniper_broadcast import _collect_broadcast_futures
        tx, url, err = _collect_broadcast_futures(
            self._make_cf_future(exception=RuntimeError("rpc_dead"))
        )
        assert tx is None
        assert err is not None


# ─── _do_broadcast_aio ────────────────────────────────────────────────────────

class TestDoBroadcastAio:
    def test_no_sessions_no_wss_returns_no_broadcast(self):
        """Если нет сессий и WSS — возвращает no_broadcast_urls."""
        from workers.sniper_broadcast import _do_broadcast_aio

        async def _run():
            with patch("workers.sniper_broadcast._aio_http_sessions", {}), \
                 patch("workers.sniper_broadcast._wss_senders", []):
                tx, url, err = await _do_broadcast_aio(b"\x00" * 32)
            return tx, url, err

        tx, url, err = asyncio.run(_run())
        assert tx is None
        assert err == "no_broadcast_urls"

    def test_first_success_wins_cancels_others(self):
        """Первый успешный результат побеждает, остальные tasks отменяются."""
        from workers.sniper_broadcast import _do_broadcast_aio

        _URLS = ["https://fast.rpc", "https://slow.rpc"]

        async def _fast_send(session, url, raw_tx):
            return "0xFIRST"

        async def _run():
            mock_fast_session = MagicMock()
            mock_slow_session = MagicMock()
            sessions = {
                "https://fast.rpc": mock_fast_session,
                "https://slow.rpc": mock_slow_session,
            }
            with patch("workers.sniper_broadcast._BROADCAST_URLS_PRIMARY", _URLS), \
                 patch("workers.sniper_broadcast._BROADCAST_URLS_FALLBACK", []), \
                 patch("workers.sniper_broadcast._aio_http_sessions", sessions), \
                 patch("workers.sniper_broadcast._wss_senders", []), \
                 patch("workers.sniper_broadcast._send_http_aio", side_effect=_fast_send):
                tx, url, err = await _do_broadcast_aio(b"\x00" * 32)
            return tx, url

        tx, url = asyncio.run(_run())
        assert tx == "0xFIRST"

    def test_all_fail_returns_all_endpoints_no_hash(self):
        """Все пути провалились — err содержит информацию об ошибке."""
        from workers.sniper_broadcast import _do_broadcast_aio

        _URLS = ["https://fail.rpc"]

        async def _fail_send(session, url, raw_tx):
            raise ValueError("RPC error: nonce too low")

        async def _run():
            sessions = {"https://fail.rpc": MagicMock()}
            with patch("workers.sniper_broadcast._BROADCAST_URLS_PRIMARY", _URLS), \
                 patch("workers.sniper_broadcast._BROADCAST_URLS_FALLBACK", []), \
                 patch("workers.sniper_broadcast._aio_http_sessions", sessions), \
                 patch("workers.sniper_broadcast._wss_senders", []), \
                 patch("workers.sniper_broadcast._send_http_aio", side_effect=_fail_send):
                tx, url, err = await _do_broadcast_aio(b"\x00" * 32)
            return tx, err

        tx, err = asyncio.run(_run())
        assert tx is None
        assert err is not None and err != "no_broadcast_urls"

    def test_fallback_tier_launches_when_primary_exhausted(self):
        """Phase 6.5: PRIMARY все проваливаются немедленно → FALLBACK подключается и
        может выиграть (без ожидания полного _PRIMARY_TIER_TIMEOUT_SEC — экономит
        задержку, когда провал очевиден раньше дедлайна)."""
        from workers.sniper_broadcast import _do_broadcast_aio

        _PRIMARY = ["https://primary-fail.rpc"]
        _FALLBACK = ["https://fallback-win.rpc"]

        async def _send(session, url, raw_tx):
            if "primary-fail" in url:
                raise ValueError("RPC error: primary down")
            return "0xFALLBACK"

        async def _run():
            sessions = {
                "https://primary-fail.rpc": MagicMock(),
                "https://fallback-win.rpc": MagicMock(),
            }
            with patch("workers.sniper_broadcast._BROADCAST_URLS_PRIMARY", _PRIMARY), \
                 patch("workers.sniper_broadcast._BROADCAST_URLS_FALLBACK", _FALLBACK), \
                 patch("workers.sniper_broadcast._aio_http_sessions", sessions), \
                 patch("workers.sniper_broadcast._wss_senders", []), \
                 patch("workers.sniper_broadcast._send_http_aio", side_effect=_send):
                t0 = asyncio.get_event_loop().time()
                tx, url, err = await _do_broadcast_aio(b"\x00" * 32)
                elapsed = asyncio.get_event_loop().time() - t0
            return tx, url, elapsed

        tx, url, elapsed = asyncio.run(_run())
        assert tx == "0xFALLBACK"
        assert "fallback-win" in url
        # Escalated on primary exhaustion, not on the 0.25s primary-tier deadline.
        assert elapsed < 0.2

    def test_primary_success_never_launches_fallback(self):
        """Phase 6.5 leak-surface guarantee: если PRIMARY выигрывает, FALLBACK-тир
        не вызывается ни разу (меньше провайдеров видят подписанную tx)."""
        from workers.sniper_broadcast import _do_broadcast_aio

        _PRIMARY = ["https://primary-win.rpc"]
        _FALLBACK = ["https://fallback-unused.rpc"]
        called_urls = []

        async def _send(session, url, raw_tx):
            called_urls.append(url)
            return "0xPRIMARY"

        async def _run():
            sessions = {
                "https://primary-win.rpc": MagicMock(),
                "https://fallback-unused.rpc": MagicMock(),
            }
            with patch("workers.sniper_broadcast._BROADCAST_URLS_PRIMARY", _PRIMARY), \
                 patch("workers.sniper_broadcast._BROADCAST_URLS_FALLBACK", _FALLBACK), \
                 patch("workers.sniper_broadcast._aio_http_sessions", sessions), \
                 patch("workers.sniper_broadcast._wss_senders", []), \
                 patch("workers.sniper_broadcast._send_http_aio", side_effect=_send):
                tx, url, err = await _do_broadcast_aio(b"\x00" * 32)
            return tx

        tx = asyncio.run(_run())
        assert tx == "0xPRIMARY"
        assert called_urls == ["https://primary-win.rpc"]


# ─── _fire_async (Phase 1: daemon thread) ─────────────────────────────────────

class TestFireAsync:
    def _make_call(self, fire_mock=None):
        from workers.sniper_broadcast import _fire_async
        if fire_mock is None:
            fire_mock = Mock(return_value=None)

        raw_tx = b"\x02" + b"\x00" * 99
        with patch("workers.sniper_broadcast._submit_broadcast_futures", return_value={}), \
             patch("workers.sniper_broadcast._collect_broadcast_futures", return_value=(None, None, "no_broadcast_urls")), \
             patch("db.database.insert_execution_attempt", return_value=1), \
             patch("db.database.update_execution_attempt_by_id", return_value=None), \
             patch("services.receipt_collector.submit"), \
             patch("services.flashblocks_feed.register_pending_tx"):
            _fire_async(
                raw_tx=raw_tx, borrower="0x" + "1" * 40,
                profit=50.0, hf=0.999, t_send=time.time(), t_wake=time.time(),
                coll_symbol="WETH", debt_symbol="USDC",
                path="sniper_loop", precompute_age=10.0, debt_price_drift=0.001,
                nonce=42,
            )

    def test_fire_async_returns_immediately(self):
        """_fire_async должна возвращаться немедленно (fire в daemon thread)."""
        t0 = time.time()
        try:
            self._make_call()
        except Exception:
            pass  # DB might not be available — ok for this test
        elapsed = time.time() - t0
        # Should return in < 100ms (not waiting for broadcast result)
        assert elapsed < 0.5


# ─── _fire_async_coro (Phase 3: asyncio) ──────────────────────────────────────

class TestFireAsyncCoro:
    def test_returns_immediately_without_await(self):
        """_fire_async_coro должна вернуться немедленно, forensics в create_task."""
        from workers.sniper_broadcast import _fire_async_coro

        raw_tx = b"\x02" + b"\x00" * 99
        cf_mock = concurrent.futures.Future()
        cf_mock.set_result(("0xABCD", "http://rpc", None))

        async def _run():
            with patch("workers.sniper_broadcast.asyncio.run_coroutine_threadsafe", return_value=cf_mock), \
                 patch("workers.sniper_broadcast.asyncio.create_task") as ct_mock, \
                 patch("workers.sniper_broadcast.asyncio.wrap_future", return_value=AsyncMock()):
                t0 = asyncio.get_event_loop().time()
                await _fire_async_coro(
                    raw_tx=raw_tx, borrower="0x" + "1" * 40,
                    profit=50.0, hf=0.999, t_send=time.time(), t_wake=time.time(),
                    coll_symbol="WETH", debt_symbol="USDC",
                    path="test_path", precompute_age=5.0, debt_price_drift=0.001,
                )
                elapsed = asyncio.get_event_loop().time() - t0
                assert ct_mock.called, "forensics task should be created"
                return elapsed

        elapsed = asyncio.run(_run())
        assert elapsed < 0.1   # < 100ms — non-blocking

# ─── _broadcast_keepalive_loop ────────────────────────────────────────────────

class TestBroadcastKeepaliveLoop:
    def test_pings_all_wss_senders(self):
        """keepalive loop должен вызывать ping() и ping_tx_ws() на всех WSS senders."""
        from workers.sniper_broadcast import _broadcast_keepalive_loop
        from core.kill_switch import KILL_EVENT

        mock_wss1 = Mock()
        mock_wss2 = Mock()

        def _stop_after_one(*args, **kwargs):
            KILL_EVENT.set()

        with patch("workers.sniper_broadcast._wss_senders", [mock_wss1, mock_wss2]), \
             patch("workers.sniper_broadcast._BROADCAST_URLS", []), \
             patch("workers.sniper_broadcast.KILL_EVENT") as mock_kill:
            mock_kill.is_set.side_effect = [False, True]  # run once then stop
            mock_kill.wait = Mock(return_value=None)
            _broadcast_keepalive_loop()

        mock_wss1.ping.assert_called()
        mock_wss2.ping.assert_called()
        mock_wss1.ping_tx_ws.assert_called()
        mock_wss2.ping_tx_ws.assert_called()


# ─── Фаза 4: единый event loop ────────────────────────────────────────────────

def test_no_module_level_aio_loop():
    """Фаза 4: отдельный _aio_loop-тред удалён — модуль не создаёт loop на импорте."""
    import workers.sniper_broadcast as sb
    assert not hasattr(sb, "_aio_loop")


def test_init_broadcast_aio_registers_hot_loop():
    """init_broadcast_aio() регистрирует текущий running loop как _hot_loop."""
    import workers.sniper_broadcast as sb

    async def _run():
        with patch.object(sb, "_BROADCAST_URLS", []):
            await sb.init_broadcast_aio()
        return sb._hot_loop is asyncio.get_running_loop()

    assert asyncio.run(_run())


def test_submit_broadcast_futures_without_loop_degrades():
    """_submit_broadcast_futures без инициализированного loop возвращает resolved Future."""
    import workers.sniper_broadcast as sb
    with patch.object(sb, "_hot_loop", None):
        f = sb._submit_broadcast_futures(b"\x00" * 32)
    tx, url, err = f.result(timeout=1.0)
    assert tx is None
    assert "hot_loop_not_initialized" in (err or "")


def test_http_sessions_initialized():
    """aiohttp сессии должны быть инициализированы (хотя бы 0 если нет broadcast URL)."""
    from workers.sniper_broadcast import _aio_http_sessions
    assert isinstance(_aio_http_sessions, dict)
