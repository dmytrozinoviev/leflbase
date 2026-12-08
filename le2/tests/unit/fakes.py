"""Подставные узлы и газ для юнит-тестов (сети нет)."""
from __future__ import annotations

import time

from chain.base_time import BaseClock
from chain.rpc import FAIL, OK, Res
from exec.validity import SendResult, tx_hash

KEY = "0x" + "11" * 32


def clock_now(n0: int = 1000) -> BaseClock:
    return BaseClock(0, n0, int(time.time() * 1000))


class FakePool:
    """nonce(addr, tag): tag-число → self.at[tag] или FAIL; 'latest' → self.latest. receipt(h) → self.receipts."""

    def __init__(self):
        self.latest = 0
        self.at: dict[int, int] = {}
        self.receipts: dict[str, dict] = {}
        self.bal = 10**18
        self.calls: list = []

    async def nonce(self, addr, tag="latest"):
        self.calls.append(("nonce", tag))
        if tag == "latest":
            return Res(OK, self.latest)
        if tag in self.at:
            return Res(OK, self.at[tag])
        return Res(FAIL, error="header not found")

    async def receipt(self, h):
        return Res(OK, self.receipts.get(h))

    async def balance(self, addr, tag="latest"):
        return Res(OK, self.bal)


class FakeGas:
    def __init__(self, base=10**7, l1=10**10):
        self.base_wei, self._l1 = base, l1

    async def l1_fee(self, size):
        return self._l1


class FakeSender:
    def __init__(self, fail_kind: str | None = None):
        self.sent: list[tuple[bytes, list]] = []
        self.fail_kind = fail_kind

    async def send(self, raw, preds):
        self.sent.append((raw, preds))
        if self.fail_kind:
            return SendResult(False, tx_hash(raw), self.fail_kind, "x", "seq", 1.0)
        return SendResult(True, tx_hash(raw), "ok", "", "seq", 1.0)


def receipt(h: str, block: int, idx: int = 3, status: int = 1, gas: int = 21000, price: int = 2 * 10**9) -> dict:
    return {"transactionHash": h, "blockNumber": hex(block), "transactionIndex": hex(idx), "status": hex(status),
            "gasUsed": hex(gas), "effectiveGasPrice": hex(price), "l1Fee": hex(10**9)}
