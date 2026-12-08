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


class FakeChain:
    """Подставная цепь для книг и аудитора: Multicall3.aggregate3 раскладывается на подвызовы, каждый ищется в
    `views[(адрес, селектор)]` → bytes | функция(аргументы, state) → bytes | None (подвызов упал)."""
    MC = "0xca11bde05977b3631167028862be2a173976ca11"

    def __init__(self):
        self.views: dict = {}
        self.slots: dict = {}
        self.receipts: dict = {}
        self.txs: dict = {}
        self.blocks: dict = {}
        self.logs: list = []
        self.head = 60_000_000
        self.fail = False
        self.calls: list = []

    def view(self, addr: str, sel: bytes, value) -> None:
        self.views[(addr.lower(), bytes(sel))] = value

    def _one(self, to: str, data: bytes, state):
        v = self.views.get((to.lower(), bytes(data[:4])))
        if callable(v):
            v = v(bytes(data[4:]), state)
        return v

    async def eth_call(self, to, data, block="latest", *, frm=None, state=None, gas=None, timeout=None):
        from chain.codec import decode
        from eth_abi import encode
        self.calls.append(("eth_call", to.lower(), block))
        if self.fail:
            return Res(FAIL, error="timeout")
        if to.lower() == self.MC:
            calls = decode(["(address,bool,bytes)[]"], data[4:])[0]
            out = [(v is not None, v or b"") for v in (self._one(t, d, state) for t, _a, d in calls)]
            return Res(OK, encode(["(bool,bytes)[]"], [out]))
        v = self._one(to, data, state)
        return Res(OK, v) if v is not None else Res("neg", error="execution reverted")

    async def storage(self, addr, slot, tag="latest"):
        if self.fail:
            return Res(FAIL, error="timeout")
        return Res(OK, self.slots.get((addr.lower(), slot), 0))

    async def receipt(self, h):
        return Res(OK, self.receipts.get(h))

    async def get_block(self, tag="latest", full=False):
        return Res(OK, self.blocks[tag]) if tag in self.blocks else Res(FAIL, error="блок не найден")

    async def block_number(self):
        return Res(OK, self.head)

    async def call(self, method, params, timeout=None, nodes=None):
        self.calls.append((method, params))
        if self.fail:
            return Res(FAIL, error="timeout")
        if method == "eth_getTransactionByHash":
            return Res(OK, self.txs.get(params[0]))
        if method == "eth_getLogs":
            f = params[0]
            a, b = int(f["fromBlock"], 16), int(f["toBlock"], 16)
            addrs = {x.lower() for x in (f["address"] if isinstance(f["address"], list) else [f["address"]])}
            return Res(OK, [lg for lg in self.logs if a <= int(lg["blockNumber"], 16) <= b
                            and lg["address"].lower() in addrs])
        return Res(FAIL, error=f"нет метода {method}")


def word(x: int) -> bytes:
    return int(x).to_bytes(32, "big", signed=x < 0)


def addr_word(a: str) -> bytes:
    return bytes(12) + bytes.fromhex(a[2:])


def log(address: str, topics: list, data: bytes | str = b"", block: int = 100, tx: str = "0x" + "aa" * 32,
        tx_idx: int = 0, log_idx: int = 0) -> dict:
    return {"address": address, "topics": [t if isinstance(t, str) else "0x" + bytes(t).hex() for t in topics],
            "data": data if isinstance(data, str) else "0x" + bytes(data).hex(), "blockNumber": hex(block),
            "transactionHash": tx, "transactionIndex": hex(tx_idx), "logIndex": hex(log_idx)}


def topic_addr(a: str) -> str:
    return "0x" + "00" * 12 + a[2:]
