"""Оператор: ключ, nonce, подпись (S1, 15.10.2026).

На сервере только ключ оператора (газ). Nonce — max(latest, pending) по всем узлам на старте, дальше локальный
счётчик (выстрелы подряд с последовательными nonce — порядок сохраняется); ресинк по «nonce too low».
Подпись — eth_account с бэкендом coincurve; без него чисто питоновский ECDSA 6–31 мс (feedback 15.10) → не стартуем.
"""
from __future__ import annotations

import threading
import time

from eth_account import Account
from eth_keys import KeyAPI

from core.rpc import OK, Pool


def ecdsa_backend() -> str:
    return type(KeyAPI().backend).__name__


def require_coincurve() -> str:
    b = ecdsa_backend()
    if b != "CoinCurveECCBackend":
        raise SystemExit(f"ECDSA backend {b}: подпись на чистом Python 6–31 мс — pip install coincurve")
    return b


class Operator:
    def __init__(self, key: str, chain_id: int):
        if not key:
            raise ValueError("OPERATOR_KEY пуст")
        self._acct = Account.from_key(key)
        self.address: str = self._acct.address
        self.chain_id = chain_id
        self._nonce: int | None = None
        self._lock = threading.Lock()

    # ── nonce ──────────────────────────────────────────────────────────────────────────────────
    def sync_nonce(self, *pools: Pool) -> dict[str, int]:
        """max(latest, pending) по всем узлам всех пулов. Хоть один ответ обязателен; сбой узла не обнуляет nonce."""
        seen: dict[str, int] = {}
        for p in pools:
            for tag in ("latest", "pending"):
                for r in p.call_all("eth_getTransactionCount", [self.address, tag], timeout=3.0):
                    if r.status == OK:
                        v = int(r.value, 16)
                        seen[f"{r.node}/{tag}"] = v
        if not seen:
            raise RuntimeError("nonce: ни один узел не ответил")
        with self._lock:
            self._nonce = max(seen.values()) if self._nonce is None else max(self._nonce, *seen.values())
        return seen

    def take_nonce(self) -> int:
        with self._lock:
            if self._nonce is None:
                raise RuntimeError("nonce не синхронизирован (sync_nonce)")
            n = self._nonce
            self._nonce += 1
            return n

    def peek_nonce(self) -> int | None:
        return self._nonce

    def reset_nonce(self) -> None:
        """После «nonce too low»: следующий sync_nonce берёт значение цепи как есть (не max с локальным)."""
        with self._lock:
            self._nonce = None

    # ── подпись ────────────────────────────────────────────────────────────────────────────────
    def sign(self, *, to: str, data: bytes | str = b"", nonce: int, gas: int, max_fee: int, max_prio: int,
             value: int = 0) -> tuple[bytes, str]:
        """Type 2 (EIP-1559). Возвращает (сырая tx, хеш 0x…)."""
        tx = {"type": 2, "chainId": self.chain_id, "nonce": nonce, "to": to, "value": value, "gas": gas,
              "maxFeePerGas": max_fee, "maxPriorityFeePerGas": max_prio,
              "data": data if isinstance(data, (bytes, bytearray)) else bytes.fromhex(data.removeprefix("0x"))}
        s = self._acct.sign_transaction(tx)
        return bytes(s.raw_transaction), "0x" + bytes(s.hash).hex()

    def sign_bench(self, n: int = 200) -> float:
        """p50 подписи type-2 tx, мс (смоук: < 1 мс с coincurve)."""
        ts = []
        for i in range(n):
            t0 = time.perf_counter()
            self.sign(to=self.address, nonce=i, gas=21000, max_fee=2 * 10**9, max_prio=10**9, data=b"\x01" * 400)
            ts.append((time.perf_counter() - t0) * 1000)
        ts.sort()
        return ts[n // 2]
