"""Multicall3.aggregate3 поверх chain.rpc (перенос lec core/multicall.py).

Все пачки одного вызова — на ОДНОМ блоке (номер, не "latest"): данные из разных блоков дали бы ложный HF.
Сбой пачки (FAIL/NEG пула) — исключение целиком: частичный снимок не принимаем (урок 21: «успешный» ответ ≠ полный);
allowFailure=True — только про отдельный подвызов.
"""
from __future__ import annotations

import asyncio

from chain.codec import decode_aggregate3, encode_aggregate3
from chain.rpc import Pool


class MulticallError(RuntimeError):
    pass


async def aggregate(pool: Pool, mc: str, calls: list[tuple[str, bytes]], block: int, batch: int = 150,
                    timeout: float = 15.0, state: dict | None = None) -> list[bytes | None]:
    """[(target, calldata)] → [returnData | None (подвызов упал)], порядок сохранён."""
    if not isinstance(block, int):
        raise MulticallError("aggregate: нужен номер блока, не тег")
    chunks = [calls[i:i + batch] for i in range(0, len(calls), batch)]

    async def one(chunk: list[tuple[str, bytes]]) -> list[bytes | None]:
        data = encode_aggregate3([(t, True, d) for t, d in chunk])
        r = await pool.eth_call(mc, data, block, timeout=timeout, state=state)
        if not r.ok:
            raise MulticallError(f"aggregate3 {len(chunk)} @ {block}: {r.status} {r.error[:200]}")
        try:
            out = decode_aggregate3(r.value, expect=len(chunk))
        except ValueError as e:                     # битый ответ узла — сбой, не вердикт: повтор следующим проходом
            raise MulticallError(f"aggregate3 {len(chunk)} @ {block}: {e}") from e
        if len(out) != len(chunk):
            raise MulticallError(f"aggregate3: {len(out)} ответов на {len(chunk)}")
        return [rd if ok else None for ok, rd in out]

    res: list[bytes | None] = []
    for part in await asyncio.gather(*(one(c) for c in chunks)):
        res.extend(part)
    return res
