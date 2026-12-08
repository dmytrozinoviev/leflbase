"""Посев книги Morpho: все позиции с долгом из индексатора Morpho (blue-api, публичный, без ключа).

Перенос v1 `services/morpho_census_api.py`. Индексатор — недоверенный источник: он даёт только СПИСОК (рынок,
заёмщик); значения позиций книга читает с цепи. Стены API: страница ≤ 500, `skip` ≤ 10000 глобально — поэтому
запрос идёт по одному рынку, а рынок крупнее стены режется пополам по диапазону borrowShares.
Гоняется на сервере: холодный старт без снимка и сверка раз в сутки (новые позиции ловят события).
"""
from __future__ import annotations

import aiohttp

URL = "https://blue-api.morpho.org/graphql"
PAGE, WALL = 500, 9500
Q_MARKETS = """query($c:Int!,$f:Int!,$s:Int!){markets(first:$f,skip:$s,where:{chainId_in:[$c],borrowShares_gte:"1"})
{items{marketId} pageInfo{countTotal}}}"""
Q_POS = """query($c:Int!,$f:Int!,$s:Int!,$m:[String!],$g:BigInt!,$l:BigInt!){marketPositions(first:$f,skip:$s,
where:{chainId_in:[$c],marketUniqueKey_in:$m,borrowShares_gte:$g,borrowShares_lte:$l})
{items{user{address} state{borrowShares}} pageInfo{countTotal}}}"""
MAX_SHARES = (1 << 128) - 1


class CensusError(RuntimeError):
    pass


async def _gql(s: aiohttp.ClientSession, query: str, variables: dict) -> dict:
    async with s.post(URL, json={"query": query, "variables": variables},
                      timeout=aiohttp.ClientTimeout(total=30)) as r:
        d = await r.json(content_type=None)
    if r.status != 200 or "errors" in d or "data" not in d:
        raise CensusError(f"blue-api {r.status}: {str(d)[:200]}")
    return d["data"]


async def _range(s, chain: int, mid: str, lo: int, hi: int, out: set, depth: int = 0) -> None:
    """Позиции рынка с borrowShares ∈ [lo, hi]; диапазон крупнее стены — пополам."""
    first = (await _gql(s, Q_POS, {"c": chain, "f": PAGE, "s": 0, "m": [mid], "g": str(lo), "l": str(hi)}))["marketPositions"]
    total = int(first["pageInfo"]["countTotal"])
    if total > WALL and lo < hi and depth < 130:
        mid_v = (lo + hi) // 2
        await _range(s, chain, mid, lo, mid_v, out, depth + 1)
        await _range(s, chain, mid, mid_v + 1, hi, out, depth + 1)
        return
    if total > WALL:
        raise CensusError(f"рынок {mid[:10]}: {total} позиций в неделимом диапазоне")
    items, skip = first["items"], 0
    while True:
        out.update((mid.lower(), it["user"]["address"].lower()) for it in items)
        skip += PAGE
        if skip >= total:
            return
        items = (await _gql(s, Q_POS, {"c": chain, "f": PAGE, "s": skip, "m": [mid], "g": str(lo),
                                       "l": str(hi)}))["marketPositions"]["items"]


async def fetch(chain_id: int = 8453) -> set[tuple[str, str]]:
    """{(marketId, заёмщик)} всех позиций с долгом. Любой сбой — CensusError: частичный посев не отдаём."""
    out: set[tuple[str, str]] = set()
    async with aiohttp.ClientSession(headers={"User-Agent": "le2/1"}) as s:
        ids, skip = [], 0
        while True:
            d = (await _gql(s, Q_MARKETS, {"c": chain_id, "f": PAGE, "s": skip}))["markets"]
            ids += [it["marketId"] for it in d["items"]]
            skip += PAGE
            if skip >= int(d["pageInfo"]["countTotal"]) or not d["items"]:
                break
        for mid in ids:
            await _range(s, chain_id, mid, 1, MAX_SHARES, out)
    return out
