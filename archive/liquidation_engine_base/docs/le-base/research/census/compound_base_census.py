#!/usr/bin/env python3
"""
Compound v3 (Comet) Base — перепись АКТИВНЫХ заёмщиков (baseBalance < 0) через
community-субграф papercliplabs "Compound V3 Base" (2hcXhs36pTBDVUmk5K2Zkr6N4UYGwaHuco2a6jyTsijo,
издатель spencer.papercliplabs.eth). Это НЕ Messari-схема (та, что движок использует
для Arbitrum Compound, services/compound_subgraph_sync.py) — под Base официального
Messari-субграфа не нашли, papercliplabs — единственный живой индексатор с полной
схемой (Position.accounting.baseBalance, знак = сторона: <0 заёмщик, >0 saver).

⚠️ Cloudflare gateway блокирует запросы без браузерного User-Agent (403 code 1010) —
ОБЯЗАТЕЛЬНО слать "User-Agent: Mozilla/5.0", иначе все 3 census-скрипта получат 403.

Запуск: python3 compound_base_census.py
Вывод: data/compound_base_census.json + сводка в stdout.
"""
import json
import os
import time
import urllib.error
import urllib.request
from collections import defaultdict

SUBGRAPH_ID = "2hcXhs36pTBDVUmk5K2Zkr6N4UYGwaHuco2a6jyTsijo"  # Compound V3 Base (papercliplabs)
ENV_PATH = "/Users/tehnoezh/Documents/Radar/liquidation_engine_v3/.env"
_PAGE_SIZE = 100  # индексаторы этого community-субграфа таймаутят на first>~150 с nested-полями
_RETRY_MAX = 5
_RETRY_DELAY = 5

OUT = os.path.join(os.path.dirname(__file__), "..", "data", "compound_base_census.json")


def _load_api_key():
    if os.environ.get("THEGRAPH_API_KEY"):
        return os.environ["THEGRAPH_API_KEY"]
    for ln in open(ENV_PATH):
        if ln.startswith("THEGRAPH_API_KEY="):
            return ln.split("=", 1)[1].strip()
    raise SystemExit("THEGRAPH_API_KEY не найден")


API_KEY = _load_api_key()
GATEWAY_URL = f"https://gateway.thegraph.com/api/{API_KEY}/subgraphs/id/{SUBGRAPH_ID}"


def _gql(query):
    payload = json.dumps({"query": query}).encode()
    req = urllib.request.Request(
        GATEWAY_URL, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
                if "errors" in data:
                    print(f"[COMPOUND_BASE_CENSUS] GQL error: {data['errors']}")
                    return None
                return data
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")[:300]
            wait = _RETRY_DELAY * attempt
            print(f"[COMPOUND_BASE_CENSUS] HTTP {e.code} {body} (attempt {attempt}/{_RETRY_MAX}) — retry in {wait}s")
            time.sleep(wait)
        except Exception as e:
            wait = _RETRY_DELAY * attempt
            print(f"[COMPOUND_BASE_CENSUS] error (attempt {attempt}/{_RETRY_MAX}): {e} — retry in {wait}s")
            time.sleep(wait)
    return None


def fetch_markets():
    data = _gql("{ markets(first:100) { id cometProxy configuration { baseToken { token { symbol } } } } }")
    if not data:
        return []
    return data.get("data", {}).get("markets", []) or []


def fetch_borrowers_for_market(market_id, t0):
    """Пагинация ВНУТРИ одного рынка — резко снижает сложность запроса и, судя
    по ручным тестам, реже ловит 'bad indexers' community-субграфа papercliplabs
    (первые 5 позиций одного рынка отвечали за 0.5с, а общий запрос по всем
    рынкам зависал на 10+ минут на 2-й странице)."""
    borrowers = {}
    last_id = ""
    page = 0
    while True:
        query = f"""{{
          positions(
            first: {_PAGE_SIZE}, orderBy: id, orderDirection: asc,
            where: {{ market: "{market_id}", accounting_: {{ baseBalance_lt: "0" }}, id_gt: "{last_id}" }}
          ) {{
            id
            account {{ id }}
            accounting {{ baseBalanceUsd }}
          }}
        }}"""
        data = None
        for macro_try in range(1, 7):
            data = _gql(query)
            if data is not None:
                break
            print(f"    [{market_id[:10]}] page {page} macro-retry {macro_try}/6...")
            time.sleep(8)
        if data is None:
            print(f"    [{market_id[:10]}] остановлено на page {page} — индексаторы недоступны")
            break
        items = data.get("data", {}).get("positions", []) or []
        if not items:
            break
        for it in items:
            addr = it["account"]["id"]
            usd = abs(float(it["accounting"]["baseBalanceUsd"] or 0))
            borrowers[addr] = borrowers.get(addr, 0) + usd
        last_id = items[-1]["id"]
        page += 1
        if page % 10 == 0:
            print(f"    [{market_id[:10]}] page {page} | {len(borrowers):,} заёмщиков | {time.time()-t0:.0f}s")
        if len(items) < _PAGE_SIZE:
            break
    return borrowers


def fetch_borrowers(markets):
    all_borrowers = {}
    market_counts = defaultdict(int)
    t0 = time.time()
    for m in markets:
        mid = m["id"]
        print(f"  рынок {mid} ...")
        bs = fetch_borrowers_for_market(mid, t0)
        market_counts[mid] = len(bs)
        for a, usd in bs.items():
            all_borrowers[a] = all_borrowers.get(a, 0) + usd
        print(f"    -> {len(bs):,} заёмщиков в этом рынке | всего уник. {len(all_borrowers):,} | {time.time()-t0:.0f}s")
    return all_borrowers, market_counts


def main():
    print(f"[COMPOUND_BASE_CENSUS] субграф {SUBGRAPH_ID[:16]}... (Compound v3 Base, papercliplabs)")
    meta = _gql("{ _meta { block { number } hasIndexingErrors } }")
    if meta:
        m = meta["data"]["_meta"]
        print(f"[COMPOUND_BASE_CENSUS] indexed block={m['block']['number']:,} hasIndexingErrors={m['hasIndexingErrors']}")

    markets = fetch_markets()
    print(f"[COMPOUND_BASE_CENSUS] {len(markets)} Comet-рынков на Base:")
    mkt_sym = {}
    for m in markets:
        sym = (((m.get("configuration") or {}).get("baseToken") or {}).get("token") or {}).get("symbol", "?")
        mkt_sym[m["id"]] = sym
        print(f"  {m['id']}  base={sym}")

    borrowers, market_counts = fetch_borrowers(markets)
    total_debt = sum(borrowers.values())

    print(f"\n=== Compound v3 Base — ПЕРЕПИСЬ активных заёмщиков ===")
    print(f"уникальных заёмщиков (baseBalance<0):  {len(borrowers):,}")
    print(f"суммарный открытый долг (по позициям):  ${total_debt:,.0f}")
    print("\n--- по рынкам (кол-во позиций-заёмщиков) ---")
    for mid, n in sorted(market_counts.items(), key=lambda x: -x[1]):
        print(f"  {n:>6}  {mkt_sym.get(mid, '?'):8s}  {mid}")

    top_borrowers = sorted(borrowers.items(), key=lambda x: -x[1])[:10]
    print("\n--- топ-10 заёмщиков по $ долга ---")
    for a, usd in top_borrowers:
        print(f"  ${usd:>12,.0f}  {a}")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({
        "subgraph_id": SUBGRAPH_ID,
        "snapshot_ts": int(time.time()),
        "unique_active_borrowers": len(borrowers),
        "total_debt_usd": total_debt,
        "markets": [{"id": m["id"], "base": mkt_sym.get(m["id"])} for m in markets],
        "market_borrower_counts": dict(market_counts),
        "top_borrowers_usd": top_borrowers,
        "addresses": sorted(borrowers.keys()),  # full flat list — needed for on-chain liveness re-check
    }, open(OUT, "w"), indent=2, default=str)
    print(f"\n[write] {os.path.abspath(OUT)}")


if __name__ == "__main__":
    main()
