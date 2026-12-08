"""HJ2 (13.11): eth_chainId на КАЖДОМ WS-подключении до подписок.

13.11 09:29 UTC base.gateway.tenderly.co после переподключения отдал newHeads чужой цепи (№ 65.56M при голове
Base 56.86M) — ложная голова Denim заморозила поллеры AnswerUpdated ~40 мин. Узел, который на этом же сокете
отвечает не тем chainId, — не наш: исключение → обычная ротация/переподключение вызывающего.
Ответы, пришедшие раньше (уведомления), не теряются — в `early`. Откат: WS_CHAIN_ID_CHECK=0.
"""
from __future__ import annotations

import asyncio
import json
import time

import config

_REQ_ID = 9001


def enabled() -> bool:
    return bool(getattr(config, "WS_CHAIN_ID_CHECK", True))


def _expected() -> int:
    return int(getattr(config, "CHAIN_ID", 8453))


def _req() -> str:
    return json.dumps({"jsonrpc": "2.0", "id": _REQ_ID, "method": "eth_chainId", "params": []})


def _verdict(msg: dict) -> None:
    if msg.get("error"):
        raise RuntimeError(f"eth_chainId error: {str(msg['error'])[:120]}")
    try:
        got = int(str(msg.get("result")), 16)
    except (TypeError, ValueError):
        raise RuntimeError(f"eth_chainId: непонятный ответ {str(msg)[:120]}")
    if got != _expected():
        raise RuntimeError(f"HJ2: чужая цепь на сокете — chainId {got} ≠ {_expected()}")


def check_sync(ws, early: list, timeout: float = 8.0) -> None:
    """websockets.sync: проверить chainId; чужие сообщения — в early."""
    ws.send(_req())
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("no eth_chainId reply")
        msg = json.loads(ws.recv(timeout=left))
        if isinstance(msg, dict) and msg.get("id") == _REQ_ID:
            return _verdict(msg)
        early.append(msg)


async def check_async(ws, timeout: float = 8.0) -> None:
    """websockets (asyncio): проверить chainId до подписок (до подписок уведомлений нет — лишнее отбрасываем)."""
    await ws.send(_req())
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("no eth_chainId reply")
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
        if isinstance(msg, dict) and msg.get("id") == _REQ_ID:
            return _verdict(msg)
