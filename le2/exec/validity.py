"""Validity tx Base — условная tx ждёт в пуле секвенсера, пока условия (AND) на состояние не станут истинны
(перенос v1 services/validity_tx.py, 05–10.11.2026; единственный механизм, доказанный деньгами).

`base_sendRawTransactionValidity(raw, {"validity": [предикат, …]})` на mainnet-sequencer.base.org. Условия проверяются
прямо перед исполнением, в том числе после более ранней tx того же блока: проба 05.11 — 23/23 в блоке триггера сразу
за ним (idx+1 при tip выше триггера). Невключённая tx на цепь не попадает и ничего не стоит.
Ограничения mainnet: верхняя граница по номеру блока обязательна, окно ≤ 15 с («maximum validity window of 15
seconds»; в доках 60). Одна условная tx на nonce; замена — только с большими tip И maxFee. Порядок и коды ошибок
доками не гарантированы («not yet stable») — судьбу nonce решает счётчик цепи (exec/nonce), а не текст ответа.

Отправка (VSF 10.11, пролив: секвенсер молчал 3 с, ушли $883): нет ответа секвенсера за `hedge_ms` — та же tx
параллельно в узлы `vt_fallback` (передают метод дословно); первый принявший — успех, «already known» — тоже успех;
отказ любого узла — вердикт секвенсера (узлы передают его как есть), висящих не ждём.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from eth_utils import keccak

from chain.rpc import FAIL, NEG, OK, Node

METHOD = "base_sendRawTransactionValidity"


def h32(x: int) -> str:
    return "0x" + int(x).to_bytes(32, "big").hex()


def pred_storage(addr: str, slot: int, op: str, value: int, mask: int | None = None) -> dict:
    """Слот `slot` контракта `addr` (после маски) `op` value. op ∈ {=, !=, <, <=, >, >=}."""
    if op not in ("=", "!=", "<", "<=", ">", ">="):
        raise ValueError(f"оператор {op!r}")
    p = {"address": addr, "slot": h32(slot), "op": op, "value": hex(int(value))}
    if mask is not None:
        p["mask"] = hex(int(mask))
    return {"type": "storage", "params": p}


def pred_block(op: str, n: int) -> dict:
    if op not in ("=", "<", "<=", ">", ">="):
        raise ValueError(f"оператор {op!r}")
    return {"type": "block_number", "params": {"op": op, "value": hex(int(n))}}


def upper_bound(preds: list[dict]) -> int | None:
    """Верхняя граница блока из предикатов (без неё секвенсер mainnet tx не примет)."""
    ubs = [int(p["params"]["value"], 16) - (1 if p["params"]["op"] == "<" else 0)
           for p in preds if p["type"] == "block_number" and p["params"]["op"] in ("<", "<=", "=")]
    return min(ubs) if ubs else None


def classify(err: str) -> str:
    """Текст ответа секвенсера → underpriced | known | nonce_low | window | funds | other.
    Только для решения «повторить / ждать / поднять цену»; судьбу nonce так не решаем."""
    e = (err or "").lower()
    if "nonce too low" in e or "nonce is too low" in e or "already been used" in e:
        return "nonce_low"
    if "underpriced" in e or ("replacement" in e and "fee" in e):
        return "underpriced"
    if "already known" in e or "known transaction" in e or "already imported" in e:
        return "known"
    if "validity window" in e or "already expired" in e or "too far" in e:
        return "window"
    if "insufficient funds" in e:
        return "funds"
    return "other"


def tx_hash(raw: bytes) -> str:
    return "0x" + keccak(bytes(raw)).hex()


@dataclass
class SendResult:
    ok: bool               # секвенсер принял в пул условных (или уже знал эту tx)
    hash: str              # наш keccak сырой tx (журнал не зависит от того, кто ответил)
    kind: str              # ok | known | err:<classify> | net
    error: str
    via: str               # seq | хост запасного | hedge
    ms: float


class ValiditySender:
    def __init__(self, sequencer: str, fallback: list[str], hedge_ms: float = 300, timeout_s: float = 3.0):
        self.seq = Node(sequencer, timeout_s, "vt_seq")
        prim = sequencer.rstrip("/")
        self.fallback = [Node(u, timeout_s, "vt_fb") for u in fallback if u.rstrip("/") != prim]
        self.hedge_ms = hedge_ms
        self.timeout_s = timeout_s
        self.stats = {"sent": 0, "errors": 0, "hedged": 0, "via_fallback": 0}

    async def close(self) -> None:
        await asyncio.gather(self.seq.close(), *(n.close() for n in self.fallback))

    async def send(self, raw: bytes, preds: list[dict]) -> SendResult:
        if upper_bound(preds) is None:
            raise ValueError("validity tx без верхней границы блока — секвенсер mainnet не примет")
        params = ["0x" + bytes(raw).hex(), {"validity": preds}]
        h = tx_hash(raw)
        t0 = time.perf_counter()
        first = asyncio.ensure_future(self.seq.call(METHOD, params))
        pending: dict[asyncio.Future, str] = {first: "seq"}
        if self.fallback and self.hedge_ms > 0:
            done, _ = await asyncio.wait({first}, timeout=self.hedge_ms / 1000)
            if not done or first.result().status == FAIL:
                self.stats["hedged"] += 1
                for n in self.fallback:
                    pending[asyncio.ensure_future(n.call(METHOD, params))] = n.host
        errs: list[str] = []
        try:
            waiting = set(pending)
            deadline = time.perf_counter() + self.timeout_s + 0.2
            while waiting:
                done, waiting = await asyncio.wait(waiting, timeout=max(0.0, deadline - time.perf_counter()),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for f in done:
                    r, via = f.result(), pending[f]
                    ms = (time.perf_counter() - t0) * 1000
                    if r.status == OK:
                        return self._done(SendResult(True, h, "ok", "", via, ms))
                    if r.status == NEG:
                        c = classify(r.error)
                        if c == "known":
                            return self._done(SendResult(True, h, "known", r.error, via, ms))
                        return self._done(SendResult(False, h, f"err:{c}", r.error, via, ms))
                    errs.append(f"{via}: {r.error[:80]}")
        finally:
            for f in pending:
                if not f.done():
                    f.cancel()
        return self._done(SendResult(False, h, "net", "; ".join(errs)[:300] or "нет ответа", "hedge",
                                     (time.perf_counter() - t0) * 1000))

    def _done(self, r: SendResult) -> SendResult:
        if r.ok:
            self.stats["sent"] += 1
            if r.via not in ("seq", "hedge"):
                self.stats["via_fallback"] += 1
        else:
            self.stats["errors"] += 1
        return r
