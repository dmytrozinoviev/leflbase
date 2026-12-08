"""
Compound WS discovery (push) — low-latency real-time Withdraw → census (2026-06-17).

Аналог Aave borrow_scanner WS-пути, но для Comet. Подписка eth_subscribe("logs") на
Withdraw (= действие «занять» в Comet) по обоим маркетам через WSS → новые заёмщики
попадают в census мгновенно, а не с лагом ≤30с HTTP-поллера (compound_discovery).

ОПЦИОНАЛЬНО и ДОПОЛНИТЕЛЬНО: HTTP-поллер остаётся надёжным baseline'ом (он же делает
eviction по AbsorbDebt/SupplyCollateral и catch-up). WS только ускоряет детект новых.
Идемпотентные upsert'ы делают перекрытие безопасным. Gated: COMPOUND_WS_DISCOVERY_ENABLED
+ "compound" ∈ SUPPORTED_PROTOCOLS + наличие WSS-эндпоинта.

Кандидаты буферизуются и сбрасываются (active_borrowers-фильтр + bulk upsert) пачкой —
по размеру буфера или дебаунс-таймеру — чтобы не делать RPC на каждое событие.
"""

from __future__ import annotations

import asyncio
import time

from web3 import Web3

import config
from core.kill_switch import KILL_EVENT
from config import WS_ORACLE
# Reuse the poller's primitives (topics, decode, filter+upsert) — single source of truth.
from services.compound_discovery import (
    _COMET_ADDRESSES,
    _WITHDRAW_TOPIC,
    _topic_addr,
    _filter_and_upsert_borrowers,
)

_FLUSH_SEC = float(getattr(config, "COMPOUND_WS_FLUSH_SEC", 10.0))
_FLUSH_AT = int(getattr(config, "COMPOUND_WS_FLUSH_AT", 20))


def _flush(buf: set) -> None:
    if not buf:
        return
    try:
        added = _filter_and_upsert_borrowers(buf, priority=True)
        if added:
            print(f"[COMPOUND_WS] +{added} borrowers (real-time)")
    except Exception as e:
        print(f"[COMPOUND_WS] flush error: {e}")


async def _ws_loop() -> None:
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider

    comets = [Web3.to_checksum_address(a) for a in _COMET_ADDRESSES]
    # Только WS_ORACLE (Alchemy WSS — одна из 3 санкционированных ролей платного ключа,
    # см. config.py). WS_ORACLE_FALLBACK (бесплатный wss://base.drpc.org) сюда намеренно
    # не подключён — воркер опциональный, HTTP-поллер остаётся надёжным baseline.
    candidates_buf_url = [u for u in [WS_ORACLE] if u]
    url_idx = 0
    fail = 0
    buf: set = set()
    last_flush = time.time()

    while not KILL_EVENT.is_set():
        url = candidates_buf_url[url_idx % len(candidates_buf_url)]
        t0 = asyncio.get_event_loop().time()
        try:
            async with AsyncWeb3(WebSocketProvider(url)) as w3:
                await w3.eth.subscribe("logs", {"address": comets, "topics": [_WITHDRAW_TOPIC]})
                print(f"[COMPOUND_WS] subscribed — {len(comets)} Comet markets (Withdraw push)")
                async for message in w3.socket.process_subscriptions():
                    if KILL_EVENT.is_set():
                        break
                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    if result:
                        try:
                            topics = result.get("topics", [])
                            if len(topics) >= 2:
                                buf.add(_topic_addr(topics[1]))  # src = borrower
                        except Exception:
                            pass
                    now = time.time()
                    if len(buf) >= _FLUSH_AT or (buf and now - last_flush >= _FLUSH_SEC):
                        await asyncio.to_thread(_flush, set(buf))
                        buf.clear()
                        last_flush = now
        except Exception as e:
            if buf:
                await asyncio.to_thread(_flush, set(buf))
                buf.clear()
                last_flush = time.time()
            if asyncio.get_event_loop().time() - t0 > 10.0:
                url_idx = 0
                fail = 0
            else:
                fail += 1
                if fail >= 3 and len(candidates_buf_url) > 1:
                    url_idx = (url_idx + 1) % len(candidates_buf_url)
                    fail = 0
                    print(f"[COMPOUND_WS] WS failed 3× — switching endpoint")
            print(f"[COMPOUND_WS] error: {e} — reconnecting in 3s")
            await asyncio.sleep(3)


def compound_ws_discovery_worker() -> None:
    """Thread entrypoint: runs the async WS push loop. Gated; no-op without a WSS endpoint."""
    if not getattr(config, "COMPOUND_WS_DISCOVERY_ENABLED", True):
        print("[COMPOUND_WS] disabled by flag — not started")
        return
    if not WS_ORACLE:
        print("[COMPOUND_WS] no WSS endpoint (WS_ORACLE) — not started")
        return
    try:
        asyncio.run(_ws_loop())
    except Exception as e:
        print(f"[COMPOUND_WS] worker crashed: {e}")
