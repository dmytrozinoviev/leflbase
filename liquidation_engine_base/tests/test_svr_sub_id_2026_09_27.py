"""
FIX-SVR-SUB-ID — ответ на eth_subscribe ищется по id, а не «первый кадр» (2026-09-27).

**Что случилось.** Lightsail 27.09 07:11: WS-ротация drpc → zan.top, подписка на
`SecondaryRoundIdUpdated` «armed» с `sub=…` (пустой id). Вторая подписка шлётся, когда
newHeads уже активна: кадр нового блока обогнал ответ на id=2, `result` взят из
уведомления → "". Все разлоки через WS молча отбрасывались (`nh_unlock=0` при 11
разлоках за 3 ч); оставался getLogs, отстающий на 4–7 с.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import workers.svr_apply_scheduler as sch


class _FakeWS:
    def __init__(self, frames):
        self._frames = list(frames)

    async def recv(self):
        if not self._frames:
            await asyncio.sleep(10)
        return json.dumps(self._frames.pop(0))


def _run(ws, req_id, timeout=0.2):
    return asyncio.run(sch._await_sub_id(ws, req_id, timeout=timeout))


def test_notification_before_reply_is_skipped():
    """Кадр newHeads перед ответом на id=2 — ровно сценарий прода 27.09."""
    ws = _FakeWS([
        {"jsonrpc": "2.0", "method": "eth_subscription",
         "params": {"subscription": "0xheads", "result": {"number": "0x1"}}},
        {"jsonrpc": "2.0", "id": 2, "result": "0xunlocksub"},
    ])
    assert _run(ws, 2) == "0xunlocksub"


def test_plain_reply():
    assert _run(_FakeWS([{"jsonrpc": "2.0", "id": 1, "result": "0xabc"}]), 1) == "0xabc"


def test_provider_error_raises_not_empty_sub():
    ws = _FakeWS([{"jsonrpc": "2.0", "id": 2,
                   "error": {"code": -32601, "message": "method not supported"}}])
    with pytest.raises(RuntimeError):
        _run(ws, 2)


def test_empty_result_raises():
    with pytest.raises(RuntimeError):
        _run(_FakeWS([{"jsonrpc": "2.0", "id": 2, "result": ""}]), 2)


def test_no_reply_times_out():
    ws = _FakeWS([{"jsonrpc": "2.0", "method": "eth_subscription",
                   "params": {"subscription": "0xheads", "result": {}}}])
    with pytest.raises(TimeoutError):
        _run(ws, 2, timeout=0.1)
