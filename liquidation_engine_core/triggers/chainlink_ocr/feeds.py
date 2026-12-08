"""Агрегаторы фидов Aave с цепи (S3, 16.10.2026).

Находка S3: за год агрегатор за прокси Chainlink менялся (OCR1 → OCR2, новые адреса) — в 204 событиях G11 нет ни
одного нынешнего агрегатора из network.toml. Зашитый адрес после апгрейда Chainlink молча выключил бы триггер
(transmit идёт в новый агрегатор, классификация его не узнаёт). Поэтому набор фидов — с цепи на блоке:

    AaveOracle.getSourceOfAsset(резерв) → источник
      aggregator()               → это прокси: агрегатор найден            (direct: WETH, GNO, EURe)
      BASE_TO_USD_AGGREGATOR()   → прокси базы (CAPO ratio: wstETH, sDAI)   → рекурсия
      ASSET_TO_USD_AGGREGATOR()  → прокси (CAPO stable: WXDAI, USDC)        → рекурсия
Резерв без Chainlink за источником (GHO — фикс. цена) — без агрегатора. Глубина ≤ 4.
"""
from __future__ import annotations

from eth_abi import decode

from core.codec import make_call_encoder
from core.multicall import aggregate
from core.rpc import Pool

enc_source = make_call_encoder("getSourceOfAsset(address)")
enc_reserves = make_call_encoder("getReservesList()")
_HOPS = [make_call_encoder(s)() for s in ("aggregator()", "BASE_TO_USD_AGGREGATOR()", "ASSET_TO_USD_AGGREGATOR()")]


def _addr(raw: bytes | None) -> str | None:
    if not raw or len(raw) != 32 or any(raw[:12]):
        return None
    a = "0x" + raw[12:].hex()
    return None if a == "0x" + "00" * 20 else a


def resolve(pool: Pool, mc: str, oracle: str, assets: list[str], block: int | str) -> dict[str, str | None]:
    """{резерв lower: агрегатор lower | None} на блоке. Сбой RPC — исключение (не «фидов нет»)."""
    out = aggregate(pool, mc, [(oracle, enc_source(a)) for a in assets], block, parallel=False)
    cur = {a.lower(): _addr(o) for a, o in zip(assets, out)}
    res: dict[str, str | None] = {a: None for a in cur}
    for _ in range(4):
        todo = {a: s for a, s in cur.items() if s}
        if not todo:
            break
        srcs = sorted(set(todo.values()))
        o = aggregate(pool, mc, [(s, h) for s in srcs for h in _HOPS], block, parallel=False)
        hop = {s: [_addr(x) for x in o[i * 3:(i + 1) * 3]] for i, s in enumerate(srcs)}
        nxt = {}
        for a, s in todo.items():
            agg, base, asset = hop[s]
            if agg:
                res[a] = agg
            elif base or asset:
                nxt[a] = base or asset
        cur = nxt
    return res


def reserves(pool: Pool, aave_pool: str, block: int | str) -> list[str]:
    r = pool.eth_call(aave_pool, enc_reserves(), block)
    return [a.lower() for a in decode(["address[]"], r.unwrap())[0]]


def feed_set(pool: Pool, mc: str, oracle: str, aave_pool: str, block: int | str) -> dict[str, list[str]]:
    """{агрегатор: [резервы]} — что слушать триггеру на этом блоке."""
    by: dict[str, list[str]] = {}
    for a, agg in resolve(pool, mc, oracle, reserves(pool, aave_pool, block), block).items():
        if agg:
            by.setdefault(agg, []).append(a)
    return by
