"""Multicall3.aggregate3 поверх core.rpc (S2, 15.10.2026).

Все пачки одного вызова — на ОДНОМ блоке (номер, не "latest"): балансы, цены и HF позиции из разных блоков
дали бы ложный HF. Сбой пачки (FAIL/NEG пула) — исключение целиком: книга не принимает частичный снимок
(feedback «RPC-ответ без ошибки ≠ полный ответ»); allowFailure=True — только про отдельный подвызов.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from core.codec import decode_aggregate3, encode_aggregate3
from core.rpc import Pool

_EXEC = ThreadPoolExecutor(max_workers=6, thread_name_prefix="mc")


class MulticallError(RuntimeError):
    pass


def aggregate(pool: Pool, mc: str, calls: list[tuple[str, bytes]], block: int | str, batch: int = 150,
              parallel: bool = True, timeout: float = 15.0, state: dict | None = None,
              block_ovr: dict | None = None) -> list[bytes | None]:
    """calls = [(target, calldata)] → [returnData | None (подвызов упал)], порядок сохранён.
    state / block_ovr — подмена кода и блока (S3: агрегатор под transmit из pending), одна на все пачки."""
    chunks = [calls[i:i + batch] for i in range(0, len(calls), batch)]

    def one(chunk):
        data = encode_aggregate3([{"target": t, "allowFailure": True, "callData": d} for t, d in chunk])
        r = pool.eth_call(mc, data, block, timeout=timeout, state=state, block_ovr=block_ovr)
        if not r.ok:
            raise MulticallError(f"aggregate3 {len(chunk)} @ {block}: {r.status} {r.error[:200]}")
        out = decode_aggregate3(r.value)
        if len(out) != len(chunk):
            raise MulticallError(f"aggregate3: {len(out)} ответов на {len(chunk)}")
        return [rd if ok else None for ok, rd in out]

    res: list[bytes | None] = []
    for part in (_EXEC.map(one, chunks) if parallel and len(chunks) > 1 else map(one, chunks)):
        res.extend(part)
    return res
