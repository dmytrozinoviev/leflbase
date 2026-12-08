"""Подпись tx — одна на весь движок (в v1 подпись была в 13 местах; урок 29).

eth_account с бэкендом coincurve: без него чистый Python 6–31 мс на подпись → `require_coincurve` на старте, иначе
движок не стартует. Nonce здесь не живёт — им владеет exec/nonce (одна реализация на EOA).
"""
from __future__ import annotations

import time

from eth_account import Account
from eth_keys import KeyAPI


def ecdsa_backend() -> str:
    return type(KeyAPI().backend).__name__


def require_coincurve() -> str:
    b = ecdsa_backend()
    if b != "CoinCurveECCBackend":
        raise SystemExit(f"ECDSA backend {b}: подпись на чистом Python 6–31 мс — pip install coincurve")
    return b


class Signer:
    def __init__(self, key: str, chain_id: int):
        if not key:
            raise ValueError("пустой ключ")
        self._acct = Account.from_key(key)
        self.address: str = self._acct.address
        self.chain_id = chain_id

    def __repr__(self) -> str:                       # ключ не печатается никогда
        return f"Signer({self.address})"

    def sign(self, *, to: str, nonce: int, gas: int, max_fee: int, max_prio: int, data: bytes | str = b"",
             value: int = 0) -> tuple[bytes, str]:
        """Type 2 (EIP-1559) → (сырая tx, хеш 0x…)."""
        if max_prio > max_fee:
            raise ValueError(f"tip {max_prio} > maxFee {max_fee}")
        tx = {"type": 2, "chainId": self.chain_id, "nonce": nonce, "to": to, "value": value, "gas": gas,
              "maxFeePerGas": max_fee, "maxPriorityFeePerGas": max_prio,
              "data": data if isinstance(data, (bytes, bytearray)) else bytes.fromhex(data.removeprefix("0x"))}
        s = self._acct.sign_transaction(tx)
        return bytes(s.raw_transaction), "0x" + bytes(s.hash).hex()

    def bench(self, n: int = 200) -> float:
        """p50 подписи, мс (смоук: < 1 мс с coincurve)."""
        ts = []
        for i in range(n):
            t0 = time.perf_counter()
            self.sign(to=self.address, nonce=i, gas=21000, max_fee=2 * 10**9, max_prio=10**9, data=b"\x01" * 400)
            ts.append((time.perf_counter() - t0) * 1000)
        ts.sort()
        return ts[n // 2]
