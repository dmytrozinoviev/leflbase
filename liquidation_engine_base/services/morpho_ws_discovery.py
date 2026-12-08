"""
Morpho Blue WS discovery (push) — real-time Borrow → census (Phase C, sprint S2 / C5, 2026-07-20).

Mirror of compound_ws_discovery for Morpho: an eth_subscribe("logs") WSS subscription on the
Morpho core Borrow topic → new borrowers hit the census in ~seconds instead of at the ≤30s
HTTP poller cadence (services/morpho_discovery.py).

OPTIONAL and ADDITIVE: the HTTP poller stays the reliable baseline (it also does the
Repay/Liquidate eviction and block catch-up). WS only accelerates new-borrower detection.
Idempotent bulk-upserts make the overlap safe. Gated: MORPHO_WS_DISCOVERY_ENABLED
+ "morpho" ∈ SUPPORTED_PROTOCOLS + a WSS endpoint (WS_ORACLE).

Candidates buffer as {market_id → borrowers} and flush by buffer size or a debounce timer,
so we never do an RPC per event. The flush reuses the poller's authoritative pipeline
(_resolve_and_register_markets → whitelist scope → active-borrowShares filter → census upsert):
single source of truth, and a non-whitelisted / repaid candidate is culled the same way.
"""

from __future__ import annotations

import asyncio
import time

from web3 import Web3

from services.url_mask import mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config
from config import WS_ORACLE
from core.kill_switch import KILL_EVENT
# Reuse the poller's primitives (topic, decoders, resolve/scope/upsert) — single source of truth.
from services.morpho_discovery import (
    _BORROW_TOPIC,
    _topic_addr,
    _market_id_hex,
    _resolve_and_register_markets,
    _filter_and_upsert,
)
from services.rpc_protocol_pool import get_protocol_w3 as _get_cold_w3
import services.ws_endpoint_pool as _wsp

# Реконнект: экспоненциальный, а не плоские 3 с. Мёртвый эндпоинт, опрашиваемый чаще,
# чем он остывает, — это не «настойчивость», а генератор того самого 429.
_RECONNECT_MIN_SEC = float(getattr(config, "MORPHO_WS_RECONNECT_MIN_SEC", 3.0))
_RECONNECT_MAX_SEC = float(getattr(config, "MORPHO_WS_RECONNECT_MAX_SEC", 60.0))
_FLUSH_SEC = float(getattr(config, "MORPHO_WS_FLUSH_SEC", 10.0))
_FLUSH_AT = int(getattr(config, "MORPHO_WS_FLUSH_AT", 20))


def _flush(buf: dict) -> None:
    """Resolve markets, scope to whitelisted, filter to live debt, upsert census (thread ctx)."""
    if not buf:
        return
    try:
        tracked = _resolve_and_register_markets(set(buf), _get_cold_w3())
        scoped = {mid: bs for mid, bs in buf.items() if mid in tracked}
        added = _filter_and_upsert(scoped)
        if added:
            print(f"[MORPHO_WS] +{added} borrowers (real-time)")
    except Exception as e:
        print(f"[MORPHO_WS] flush error: {e}")


async def _ws_loop() -> None:
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider

    morpho_addr = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    # 2026-09-03. Было: `urls = [u for u in [WS_ORACLE] if u]` — список из ОДНОГО
    # элемента, при этом ниже стояла ветка `if fail >= 3 and len(urls) > 1: switch`,
    # мёртвая по построению. Комментарий объяснял это тем, что воркер необязательный,
    # а HTTP-поллер — надёжная база. На практике эффект был обратный: Alchemy WSS начал
    # отвечать `429` на рукопожатии, и воркер долбил его КАЖДЫЕ 3 СЕКУНДЫ часами (по 5
    # внутренних ретраев web3 = ~1.7 рукопожатия/с), сам поддерживая тот лимит, в
    # который упирался, и заодно мешая price_feed_loop — основному стриму Chainlink на
    # том же URL. Теперь общий пул с кулдауном (services/ws_endpoint_pool): отказ по
    # лимиту уводит эндпоинт из ротации для ВСЕХ воркеров, а не ускоряет ретраи.
    if not _wsp.candidates():
        print("[MORPHO_WS] нет ни одного WSS-эндпоинта — воркер не запущен")
        return
    fail = 0
    backoff = _RECONNECT_MIN_SEC
    buf: dict = {}
    last_flush = time.time()

    while not KILL_EVENT.is_set():
        url = _wsp.pick()
        t0 = asyncio.get_event_loop().time()
        try:
            async with AsyncWeb3(WebSocketProvider(url)) as w3:
                await w3.eth.subscribe("logs", {"address": morpho_addr, "topics": [_BORROW_TOPIC]})
                _wsp.mark_ok(url)
                fail = 0
                backoff = _RECONNECT_MIN_SEC
                print(f"[MORPHO_WS] subscribed — Morpho core {morpho_addr[:10]}… "
                      f"(Borrow push) via {_wsp.label(url)}")
                async for message in w3.socket.process_subscriptions():
                    if KILL_EVENT.is_set():
                        break
                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    if result:
                        try:
                            topics = result.get("topics", [])
                            if len(topics) >= 3:
                                mid = _market_id_hex(topics[1])
                                buf.setdefault(mid, set()).add(_topic_addr(topics[2]))  # onBehalf
                        except Exception:
                            pass
                    now = time.time()
                    buffered = sum(len(bs) for bs in buf.values())
                    if buffered >= _FLUSH_AT or (buf and now - last_flush >= _FLUSH_SEC):
                        await asyncio.to_thread(_flush, {m: set(b) for m, b in buf.items()})
                        buf.clear()
                        last_flush = now
        except Exception as e:
            if buf:
                await asyncio.to_thread(_flush, {m: set(b) for m, b in buf.items()})
                buf.clear()
                last_flush = time.time()
            # Соединение прожило дольше 10 с — это обрыв, а не отказ эндпоинта.
            if asyncio.get_event_loop().time() - t0 > 10.0:
                fail = 0
                backoff = _RECONNECT_MIN_SEC
            else:
                fail += 1
                cd = _wsp.mark_fail(url, e)
                # Ретраить чаще, чем эндпоинт остывает, бессмысленно — именно этим
                # прежний плоский `sleep(3)` и поддерживал 429 у Alchemy.
                backoff = min(max(backoff * 2, _RECONNECT_MIN_SEC), _RECONNECT_MAX_SEC)
                if fail == 1 or fail % 20 == 0:
                    print(f"[MORPHO_WS] {_wsp.label(url)} отказ #{fail}: "
                          f"{_mask_urls(e)[:90]} — кулдаун {cd:.0f}s, повтор через {backoff:.0f}s")
            await asyncio.sleep(backoff)


def morpho_ws_discovery_worker() -> None:
    """Thread entrypoint: runs the async WS push loop. Gated; no-op without a WSS endpoint."""
    if not getattr(config, "MORPHO_WS_DISCOVERY_ENABLED", True):
        print("[MORPHO_WS] disabled by flag — not started")
        return
    # Гейт по всему пулу, а не по одному WS_ORACLE: воркер умеет работать и на резерве.
    if not _wsp.candidates():
        print("[MORPHO_WS] no WSS endpoint (WS_ORACLE / WS_ORACLE_FALLBACK / …) — not started")
        return
    try:
        asyncio.run(_ws_loop())
    except Exception as e:
        print(f"[MORPHO_WS] worker crashed: {e}")
