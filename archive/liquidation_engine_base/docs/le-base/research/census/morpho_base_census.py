#!/usr/bin/env python3
"""
Morpho Blue Base — перепись АКТИВНЫХ заёмщиков (открытый долг > 0) через
Morpho blue-api.morpho.org/graphql (тот же keyless индексатор, что движок
использует для Arbitrum — services/morpho_census_api.py), chainId=8453 (Base).

Это НЕ поток ликвидаций (strategy_expansion/base/morpho уже посчитал 21,243
события/400д) — это МГНОВЕННЫЙ СНИМОК рынка: сколько сейчас открытых позиций
с долгом. Аналог метрики "25,953 active" на Aave Arbitrum (см. OHIO.md).

ВАЖНО: blue-api ограничивает marketPositions(skip<=10000) — на Base 4215+
рынков (permissionless factory), глобальная пагинация упирается в лимит уже
на ~2 крупных рынках. Обход: (1) сначала список рынков с активным долгом
(markets, orderBy=BorrowAssetsUsd), (2) затем позиции ПО КАЖДОМУ рынку
отдельно (marketUniqueKey_in=[market]) — skip сбрасывается на каждый рынок.

Запуск: python3 morpho_base_census.py
Вывод: data/morpho_base_census.json + сводка в stdout.
"""
import json
import os
import time
import urllib.request
from collections import defaultdict

_ENDPOINT = "https://blue-api.morpho.org/graphql"
_CHAIN_ID = 8453  # Base
_PAGE_SIZE = 500
_RETRY_MAX = 5
_RETRY_DELAY = 5
_MIN_MARKET_DEBT_USD = 1.0  # рынки с долгом ниже — пыль, не тратим запросы

OUT = os.path.join(os.path.dirname(__file__), "..", "data", "morpho_base_census.json")

_MARKETS_QUERY = """
query Markets($chainId: Int!, $first: Int!, $skip: Int!) {
  markets(
    first: $first, skip: $skip,
    orderBy: BorrowAssetsUsd, orderDirection: Desc,
    where: { chainId_in: [$chainId] }
  ) {
    items {
      marketId
      loanAsset { symbol }
      collateralAsset { symbol }
      state { borrowAssetsUsd }
    }
    pageInfo { countTotal }
  }
}
"""

_POSITIONS_QUERY = """
query Positions($market: String!, $first: Int!, $skip: Int!) {
  marketPositions(
    first: $first, skip: $skip,
    where: { marketUniqueKey_in: [$market], borrowShares_gte: "1" }
  ) {
    items { user { address } state { borrowAssetsUsd } }
    pageInfo { countTotal }
  }
}
"""

# keyset-фоллбэк для рынков, где marketPositions упирается в blue-api лимит
# skip<=10000 (см. USDC/cbBTC, 34,656 реальных позиций при лимите в 10k) —
# сортируем по borrowShares desc и после каждого исчерпанного skip-окна
# сужаем where.borrowShares_lte до значения последней увиденной позиции минус 1,
# сбрасывая skip на 0. Проверено вручную: даёт ровно countTotal (34,656/34,656).
_POSITIONS_QUERY_KEYSET = """
query Positions($first: Int!, $skip: Int!, $where: MarketPositionFilters) {
  marketPositions(
    first: $first, skip: $skip,
    orderBy: BorrowShares, orderDirection: Desc,
    where: $where
  ) {
    items { user { address } state { borrowAssetsUsd borrowShares } }
    pageInfo { countTotal }
  }
}
"""


def _gql(query, variables):
    data = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        _ENDPOINT, data=data,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode())
                if "errors" in result:
                    print(f"[MORPHO_CENSUS] GQL errors: {result['errors']}")
                    return None
                return result
        except Exception as e:
            wait = _RETRY_DELAY * attempt
            print(f"[MORPHO_CENSUS] fetch error (attempt {attempt}/{_RETRY_MAX}): {e} — retry in {wait}s")
            time.sleep(wait)
    return None


def fetch_markets_with_debt():
    """Все рынки Base с активным долгом, отсортированы по BorrowAssetsUsd desc."""
    markets = []
    skip = 0
    while True:
        result = _gql(_MARKETS_QUERY, {"chainId": _CHAIN_ID, "first": 200, "skip": skip})
        if result is None:
            break
        mk = result.get("data", {}).get("markets", {}) or {}
        items = mk.get("items", []) or []
        if not items:
            break
        stop = False
        for it in items:
            debt = (it.get("state") or {}).get("borrowAssetsUsd") or 0
            if debt < _MIN_MARKET_DEBT_USD:
                stop = True
                break
            markets.append({
                "marketId": it["marketId"],
                "loan": (it.get("loanAsset") or {}).get("symbol", "?"),
                "collateral": (it.get("collateralAsset") or {}).get("symbol", "?"),
                "debt_usd": debt,
            })
        if stop or len(items) < 200:
            break
        skip += 200
    return markets


def fetch_positions_for_market(market_key):
    borrowers = {}
    skip = 0
    hit_cap = False
    while True:
        result = _gql(_POSITIONS_QUERY, {"market": market_key, "first": _PAGE_SIZE, "skip": skip})
        if result is None:
            break
        mp = result.get("data", {}).get("marketPositions", {}) or {}
        items = mp.get("items", []) or []
        if not items:
            break
        for item in items:
            addr = (item.get("user") or {}).get("address", "")
            usd = (item.get("state") or {}).get("borrowAssetsUsd") or 0
            if addr:
                borrowers[addr] = usd
        skip += len(items)
        if len(items) < _PAGE_SIZE:
            break
        if skip > 9500:
            total = mp.get("pageInfo", {}).get("countTotal", 0)
            hit_cap = True
            print(f"    ! рынок {market_key[:12]} упирается в skip-лимит API "
                  f"({skip}/{total} позиций забрано) — переключаюсь на keyset-continuation")
            break
    if hit_cap:
        borrowers = _fetch_positions_keyset(market_key, seed=borrowers)
    return borrowers


def _fetch_positions_keyset(market_key, seed=None):
    """Continuation поверх fetch_positions_for_market для рынков, упёршихся в
    skip<=10000: сортировка BorrowShares desc + сужение borrowShares_lte до
    границы последней увиденной позиции на каждом раунде (см. комментарий у
    _POSITIONS_QUERY_KEYSET)."""
    borrowers = dict(seed or {})
    max_shares = None
    total_reported = None
    for _round in range(50):  # safety cap, реальный рынок закрывается за 4 раунда
        where = {"marketUniqueKey_in": [market_key], "borrowShares_gte": "1"}
        if max_shares is not None:
            where["borrowShares_lte"] = str(max_shares)
        skip = 0
        last_shares = None
        got_new = False
        exhausted = False
        while True:
            result = _gql(_POSITIONS_QUERY_KEYSET, {"first": _PAGE_SIZE, "skip": skip, "where": where})
            if result is None:
                break
            mp = result.get("data", {}).get("marketPositions", {}) or {}
            items = mp.get("items", []) or []
            total_reported = mp.get("pageInfo", {}).get("countTotal", total_reported)
            if not items:
                exhausted = True
                break
            for item in items:
                addr = (item.get("user") or {}).get("address", "")
                st = item.get("state") or {}
                usd = st.get("borrowAssetsUsd") or 0
                shares = st.get("borrowShares")
                if not addr:
                    continue
                if addr not in borrowers:
                    got_new = True
                borrowers[addr] = usd
                if shares is not None:
                    last_shares = int(shares)
            skip += len(items)
            if len(items) < _PAGE_SIZE:
                exhausted = True
                break
            if skip > 9500:
                break
        if exhausted or not got_new or last_shares is None:
            break
        max_shares = last_shares - 1
        if max_shares < 1:
            break
    print(f"    keyset-continuation: собрано {len(borrowers)} на рынке {market_key[:12]}")
    return borrowers


def main():
    print(f"[MORPHO_CENSUS] шаг 1/2 — список рынков Base с активным долгом...")
    t0 = time.time()
    markets = fetch_markets_with_debt()
    print(f"[MORPHO_CENSUS] {len(markets)} рынков с долгом>=${_MIN_MARKET_DEBT_USD} ({time.time()-t0:.0f}s)")

    print(f"[MORPHO_CENSUS] шаг 2/2 — позиции по каждому рынку...")
    market_borrowers = {}
    borrower_debt_usd = defaultdict(float)
    for i, m in enumerate(markets):
        bs = fetch_positions_for_market(m["marketId"])
        market_borrowers[m["marketId"]] = bs
        for a, usd in bs.items():
            borrower_debt_usd[a] += usd
        if (i + 1) % 25 == 0 or (i + 1) == len(markets):
            uniq = len(borrower_debt_usd)
            print(f"  [{i+1}/{len(markets)}] рынков обработано | {uniq} уник. заёмщиков сейчас | {time.time()-t0:.0f}s")

    all_borrowers = set(borrower_debt_usd)
    total_debt = sum(borrower_debt_usd.values())

    print(f"\n=== Morpho Base — ПЕРЕПИСЬ активных заёмщиков (снимок {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}) ===")
    print(f"уникальных заёмщиков (долг>0): {len(all_borrowers):,}")
    print(f"рынков с активным долгом:      {len(markets):,} (из {4215} всего на Base)")
    print(f"суммарный открытый долг:       ${total_debt:,.0f}")

    print("\n--- топ-15 рынков по открытому долгу ---")
    for m in markets[:15]:
        n = len(market_borrowers.get(m["marketId"], {}))
        print(f"  ${m['debt_usd']:>14,.0f}  {n:>5} заёмщ.  {m['loan']}/{m['collateral']}  {m['marketId'][:12]}")

    print("\n--- концентрация долга по заёмщикам (кит-риск, не про ликвидаторов) ---")
    top_borrowers = sorted(borrower_debt_usd.items(), key=lambda x: -x[1])[:10]
    for a, usd in top_borrowers:
        print(f"  ${usd:>14,.0f}  {a}")
    top10_debt = sum(v for _, v in top_borrowers)
    if total_debt:
        print(f"  top10 заёмщиков = {100*top10_debt/total_debt:.1f}% открытого долга")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({
        "chain_id": _CHAIN_ID,
        "snapshot_ts": int(time.time()),
        "unique_borrowers": len(all_borrowers),
        "markets_with_debt": len(markets),
        "markets_total_on_chain": 4215,
        "total_debt_usd": total_debt,
        "markets": markets,
        "market_borrower_counts": {k: len(v) for k, v in market_borrowers.items()},
        "top_borrowers_usd": top_borrowers,
        # per-market address lists — needed for on-chain liveness re-check (position()
        # is scoped to a market, unlike Aave's single-Pool getUserAccountData)
        "addresses_by_market": {k: sorted(v.keys()) for k, v in market_borrowers.items()},
    }, open(OUT, "w"), indent=2, default=str)
    print(f"\n[write] {os.path.abspath(OUT)}")


if __name__ == "__main__":
    main()
