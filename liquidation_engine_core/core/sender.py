"""Отправка подписанной tx на все узлы `rpc.send` параллельно (S1, 15.10.2026).

Было (le-base raw_rpc_sender): Arbitrum/Base — WSS к секвенсору, трекер RPC, разбор seq_est. На Gnosis секвенсора
нет: tx расходится по p2p, ставка на то, что хотя бы один узел из списка быстро её распространит → fan-out HTTP.

Исход по узлу — Res из core.rpc. «already known» — тоже принято (другой узел уже раздал). Хеш считаем сами
(keccak сырой tx), а не берём у узла: журнал не зависит от того, кто ответил первым.
"""
from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from eth_utils import keccak

from core.rpc import NEG, OK, Pool, Res

_EXEC = ThreadPoolExecutor(max_workers=12, thread_name_prefix="send")
_KNOWN = ("already known", "alreadyknown", "known transaction")


def accepted(r: Res) -> bool:
    return r.status == OK or (r.status == NEG and any(w in r.error.lower() for w in _KNOWN))


@dataclass
class SendReport:
    tx_hash: str
    t_send: float                          # time.time() начала fan-out
    results: list[Res] = field(default_factory=list)
    first_ack_ms: float | None = None      # первый принявший узел, от начала

    @property
    def ok(self) -> bool:
        return any(accepted(r) for r in self.results)

    @property
    def nonce_too_low(self) -> bool:
        return any(r.status == NEG and "nonce too low" in r.error.lower() for r in self.results)

    def summary(self) -> dict:
        return {"hash": self.tx_hash, "ok": self.ok, "first_ack_ms": self.first_ack_ms,
                "nodes": {r.node: [r.status, round(r.ms, 1), r.error[:80]] for r in self.results}}


class Sender:
    def __init__(self, pool: Pool, timeout: float = 1.5):
        self.pool = pool
        self.timeout = timeout

    def broadcast(self, raw: bytes) -> SendReport:
        """Ждёт все узлы (не дольше timeout + 0.2 с). Порядок прихода в сеть от ожидания не зависит — запросы уже ушли."""
        hx = "0x" + raw.hex()
        rep = SendReport("0x" + keccak(raw).hex(), time.time())
        t0 = time.perf_counter()
        futs = {_EXEC.submit(n.call, "eth_sendRawTransaction", [hx], self.timeout): n for n in self.pool.nodes}
        pending = set(futs)
        deadline = t0 + self.timeout + 0.2
        while pending:
            done, pending = wait(pending, timeout=max(0.0, deadline - time.perf_counter()),
                                 return_when=FIRST_COMPLETED)
            if not done:
                break
            for f in done:
                r = f.result()
                rep.results.append(r)
                if rep.first_ack_ms is None and accepted(r):
                    rep.first_ack_ms = (time.perf_counter() - t0) * 1000
        for f in pending:
            rep.results.append(Res("fail", error="не дождались", node=futs[f].host))
        return rep

    def warm(self) -> list[Res]:
        """Держать keep-alive тёплым (узлы рвут простаивающие соединения за 30–90 с)."""
        return self.pool.call_all("eth_chainId", [], timeout=2.0)
