"""
BR17 (каскад 08.10, путь выстрела p50 1.68 с: confirm 648 мс, send 393 мс):
  BR17a — у секвенсера свой пул и тёплые соединения, общий лимит пула 128 (было 32 на все хосты);
  BR17b — сначала только секвенсер, остальной первый эшелон — если хэша нет за окно/ошибка;
  BR17c — монитор лага hot loop;
  BR17d — хедж confirm: следующее звено параллельно, если текущее молчит дольше окна.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock, patch

import config
import workers.sniper_broadcast as sb
import workers.morpho_gate as mg

_SEQ = "https://mainnet-sequencer.base.org"
_NAT = "https://mainnet.base.org"
_PUB = "https://base-rpc.publicnode.com"
_FB = "https://fallback.example"


def _race(send, *, seq_first_s=0.04, fallback=()):
    primary = [_SEQ, _NAT, _PUB]
    calls: list = []

    async def _send(session, url, raw_tx):
        calls.append((url, time.perf_counter()))
        return await send(url)

    async def _run():
        sessions = {u: MagicMock() for u in primary + list(fallback)}
        with patch.object(sb, "_BROADCAST_URLS_PRIMARY", primary), \
             patch.object(sb, "_BROADCAST_URLS_FALLBACK", list(fallback)), \
             patch.object(sb, "_aio_http_sessions", sessions), \
             patch.object(sb, "_wss_senders", []), \
             patch.object(sb, "_SEQ_FIRST_S", seq_first_s), \
             patch.object(config, "BROADCAST_SEQUENCER_DIRECT", True), \
             patch.object(config, "RPC_SEQUENCER_DIRECT", _SEQ), \
             patch.object(sb, "_send_http_aio", side_effect=_send):
            t0 = time.perf_counter()
            r = await sb._do_broadcast_aio(b"\x02" * 32)
            await asyncio.sleep(0.02)
            return r, [(u, t - t0) for u, t in calls]

    return asyncio.run(_run())


def test_fast_sequencer_goes_alone():
    async def send(url):
        await asyncio.sleep(0.005)
        return "0x" + url[-4:]
    (tx, url, _), calls = _race(send)
    assert url == _SEQ
    assert [u for u, _ in calls] == [_SEQ]          # эшелон не запускался


def test_slow_sequencer_widens_after_window():
    async def send(url):
        await asyncio.sleep(0.3 if url == _SEQ else 0.005)
        return "0x" + url[-4:]
    (tx, url, _), calls = _race(send, seq_first_s=0.04)
    assert url in (_NAT, _PUB)
    t = dict(calls)
    assert t[_NAT] >= 0.035 and t[_PUB] >= 0.035    # эшелон — после окна


def test_sequencer_error_widens_immediately_before_fallback():
    async def send(url):
        if url == _SEQ:
            raise ValueError("RPC error: rpc method is not allowed")
        await asyncio.sleep(0.005)
        return "0x" + url[-4:]
    (tx, url, _), calls = _race(send, seq_first_s=0.5, fallback=(_FB,))
    assert url in (_NAT, _PUB)
    t = dict(calls)
    assert t[_NAT] < 0.1                           # не ждали окна 0.5 с
    assert _FB not in t                            # резервный эшелон не трогали


def test_flag_off_launches_whole_tier():
    async def send(url):
        await asyncio.sleep(0.005)
        return "0x" + url[-4:]
    (_tx, _url, _), calls = _race(send, seq_first_s=0.0)
    assert {u for u, _ in calls} == {_SEQ, _NAT, _PUB}


def test_loop_lag_monitor_reports_stall(capsys):
    async def _run():
        task = asyncio.create_task(sb._loop_lag_monitor_aio())
        await asyncio.sleep(0.06)
        time.sleep(0.25)                            # блокируем цикл
        await asyncio.sleep(0.1)
        task.cancel()
    import threading
    ev = threading.Event()
    with patch.object(sb, "_LOOP_LAG_WARN_MS", 100.0), patch.object(sb, "KILL_EVENT", ev):
        asyncio.run(_run())
        ev.set()                                       # гасим сторожа этого теста
        time.sleep(0.05)
    sb._loop_beat[0] = 0.0
    assert "[LOOP_LAG] stall" in capsys.readouterr().out


# ── BR17d: хедж confirm ────────────────────────────────────────────────────────────
class _Slow:
    def __init__(self, delay, verdict):
        self.delay, self.verdict, self.calls = delay, verdict, 0

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.calls += 1
        time.sleep(self.delay)
        return (self.verdict, 10 ** 27, {"hf": 0.99})


def _confirm(chain, hedge_ms):
    with patch.object(mg, "_get_confirm_fetchers", lambda: chain), \
         patch.object(mg, "_CONFIRM_HEDGE_S", hedge_ms / 1000.0), \
         patch.object(mg, "_CONFIRM_MAX_ENDPOINTS", 2), \
         patch.object(mg, "_CONFIRM_SPREAD_N", 1), \
         patch.object(mg._cv, "fresh_guard", lambda: False):
        t0 = time.perf_counter()
        r = mg._confirm_sync("0x" + "ab" * 20, {"collateral_symbol": "WETH", "debt_symbol": "USDC"})
        return r, time.perf_counter() - t0


def test_hedge_takes_fast_second_link():
    slow, fast = _Slow(0.4, True), _Slow(0.01, True)
    r, dt = _confirm([("slow", slow, None), ("fast", fast, None)], hedge_ms=50)
    assert r[0] is True and r[3] == "fast"
    assert dt < 0.2


def test_hedge_not_launched_when_first_is_fast():
    first, second = _Slow(0.005, True), _Slow(0.005, True)
    r, _ = _confirm([("a", first, None), ("b", second, None)], hedge_ms=50)
    assert r[3] == "a" and second.calls == 0


def test_hedge_off_is_sequential():
    slow, fast = _Slow(0.15, True), _Slow(0.01, True)
    r, dt = _confirm([("slow", slow, None), ("fast", fast, None)], hedge_ms=0)
    assert r[3] == "slow" and dt >= 0.15


# ── BR17e: платный узел — во второй волне отправки ────────────────────────────────
def _cfg(**kw):
    base = dict(RPC_SEQUENCER_DIRECT=_SEQ, BROADCAST_SEQUENCER_DIRECT=True, RPC_EXEC_PRIMARY="",
                RPC_NATIVE=_NAT, RPC_TENDERLY="", RPC_DRPC="", RPC_PUBLICNODE=_PUB, RPC_BLASTAPI="",
                RPC_CHAINSTACK="", RPC_ANKR="", RPC_DRPC_KEY="", RPC_THIRDWEB_KEYED="",
                RPC_BLOCKPI="", RPC_ALLTHATNODE="", RPC_THIRDWEB="", RPC_GETBLOCK="",
                RPC_INFURA=_FB, RPC_DWELLIR="", RPC_DWELLIR_2="", RPC_ZAN="", RPC_TATUM="",
                RPC_NODEREAL="", RPC_1RPC="", BROADCAST_PAID_URLS="",
                BROADCAST_PAID_USE_RESERVED=True,
                MORPHO_CONFIRM_RESERVED_URLS="Ankr=https://rpc.ankr.com/base/KEYB")
    base.update(kw)
    from types import SimpleNamespace
    return SimpleNamespace(**base)


def test_paid_from_reserved_lands_in_primary_after_native():
    p, f = sb._build_broadcast_tiers(_cfg())
    assert p[:3] == [_SEQ, _NAT, "https://rpc.ankr.com/base/KEYB"]
    assert "https://rpc.ankr.com/base/KEYB" not in f


def test_paid_explicit_overrides_reserved_and_can_be_off():
    p, _ = sb._build_broadcast_tiers(_cfg(BROADCAST_PAID_URLS="https://paid.example/k"))
    assert "https://paid.example/k" in p and "https://rpc.ankr.com/base/KEYB" not in p
    p, _ = sb._build_broadcast_tiers(_cfg(BROADCAST_PAID_USE_RESERVED=False))
    assert not any("ankr" in u for u in p)


def test_paid_goes_in_second_wave_not_with_sequencer():
    paid = "https://rpc.ankr.com/base/KEYB"
    primary = [_SEQ, _NAT, paid]
    calls = []

    async def _send(session, url, raw_tx):
        calls.append(url)
        await asyncio.sleep(0.3 if url == _SEQ else 0.005)
        return "0x1"

    async def _run():
        with patch.object(sb, "_BROADCAST_URLS_PRIMARY", primary), \
             patch.object(sb, "_BROADCAST_URLS_FALLBACK", []), \
             patch.object(sb, "_aio_http_sessions", {u: MagicMock() for u in primary}), \
             patch.object(sb, "_wss_senders", []), \
             patch.object(sb, "_SEQ_FIRST_S", 0.04), \
             patch.object(config, "BROADCAST_SEQUENCER_DIRECT", True), \
             patch.object(config, "RPC_SEQUENCER_DIRECT", _SEQ), \
             patch.object(sb, "_send_http_aio", side_effect=_send):
            r = await sb._do_broadcast_aio(b"\x02")
            await asyncio.sleep(0.35)
            return r

    asyncio.run(_run())
    assert calls[0] == _SEQ and paid in calls[1:]


# ── BR18d: сторож стеков ──────────────────────────────────────────────────────────
def _hog_cpu(sec):
    t = time.perf_counter()
    x = 0
    while time.perf_counter() - t < sec:
        x += 1
    return x


def test_stall_sampler_names_the_blocking_code(capsys):
    async def _run():
        task = asyncio.create_task(sb._loop_lag_monitor_aio())
        await asyncio.sleep(0.1)
        _hog_cpu(0.4)                                  # держим цикл CPU-работой
        await asyncio.sleep(0.15)
        task.cancel()
    import threading
    ev = threading.Event()
    with patch.object(sb, "_STALL_SAMPLE_S", 0.1), patch.object(sb, "KILL_EVENT", ev), \
         patch.object(sb, "_PROJECT_MARK", ("test_br17_latency",)):
        asyncio.run(_run())
        ev.set()
        time.sleep(0.05)
    sb._loop_beat[0] = 0.0
    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if l.startswith("[LOOP_STALL]")]
    assert any("_hog_cpu" in l and "loop_busy=" in l for l in lines), lines
