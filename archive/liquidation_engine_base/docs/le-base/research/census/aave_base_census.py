#!/usr/bin/env python3
"""
Aave v3 Base — перепись АКТИВНЫХ заёмщиков (borrowedReservesCount > 0) через
официальный субграф Aave (aave/protocol-subgraphs, схема "users"/"reserves" —
ТА ЖЕ схема, что services/subgraph_sync.py использует для Arbitrum, только
THEGRAPH_SUBGRAPH_ID сменён на Base-деплой).

Subgraph ID найден в официальном README aave/protocol-subgraphs (таблица
Production networks → "Base V3"):
  https://thegraph.com/explorer/subgraphs/GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF
(НЕ путать с Messari-версией "Aave V3 Base" D7mapexM5ZsQckLJai2FawTKXJ7CqYGKM8PErnS3cJi9 —
у неё другая схема, не users/borrowedReservesCount).

THEGRAPH_API_KEY читаем из liquidation_engine_v3/.env (тот же ключ, что движок
использует на Arbitrum).

Запуск: python3 aave_base_census.py
Вывод: data/aave_base_census.json + сводка в stdout.
"""
import json
import os
import time
import urllib.error
import urllib.request

SUBGRAPH_ID = "GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF"  # Aave v3 Base (official aave/protocol-subgraphs)
ENV_PATH = "/Users/tehnoezh/Documents/Radar/liquidation_engine_v3/.env"
_PAGE_SIZE = 1000
_RETRY_MAX = 5
_RETRY_DELAY = 5

OUT = os.path.join(os.path.dirname(__file__), "..", "data", "aave_base_census.json")


def _load_api_key():
    if os.environ.get("THEGRAPH_API_KEY"):
        return os.environ["THEGRAPH_API_KEY"]
    for ln in open(ENV_PATH):
        if ln.startswith("THEGRAPH_API_KEY="):
            return ln.split("=", 1)[1].strip()
    raise SystemExit("THEGRAPH_API_KEY не найден — задай env var или проверь ENV_PATH")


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
                    print(f"[AAVE_BASE_CENSUS] GQL error: {data['errors']}")
                    return None
                return data
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print(f"[AAVE_BASE_CENSUS] auth error {e.code} — проверь THEGRAPH_API_KEY / subgraph id")
                return None
            body = e.read().decode(errors="ignore")[:300]
            wait = _RETRY_DELAY * attempt
            print(f"[AAVE_BASE_CENSUS] HTTP {e.code} {body} (attempt {attempt}/{_RETRY_MAX}) — retry in {wait}s")
            time.sleep(wait)
        except Exception as e:
            wait = _RETRY_DELAY * attempt
            print(f"[AAVE_BASE_CENSUS] error (attempt {attempt}/{_RETRY_MAX}): {e} — retry in {wait}s")
            time.sleep(wait)
    return None


def fetch_borrowers():
    """Пагинация по users(borrowedReservesCount_gt: 0), id_gt cursor."""
    addresses = []
    last_id = ""
    page = 0
    t0 = time.time()
    while True:
        query = f"""{{
          users(
            first: {_PAGE_SIZE},
            orderBy: id, orderDirection: asc,
            where: {{ borrowedReservesCount_gt: 0, id_gt: "{last_id}" }}
          ) {{ id borrowedReservesCount }}
        }}"""
        data = _gql(query)
        if data is None:
            print(f"[AAVE_BASE_CENSUS] остановлено на page {page} — ошибка GQL")
            break
        users = data.get("data", {}).get("users", [])
        if not users:
            break
        addresses.extend(u["id"] for u in users)
        last_id = users[-1]["id"]
        page += 1
        if page % 10 == 0:
            print(f"[AAVE_BASE_CENSUS] page {page} | {len(addresses):,} адресов | {time.time()-t0:.0f}s")
        if len(users) < _PAGE_SIZE:
            break
        time.sleep(0.1)
    return addresses


def fetch_indexing_status():
    """Sanity-check: субграф реально синкнут к голове цепи?"""
    data = _gql("{ _meta { block { number } hasIndexingErrors } }")
    if data:
        return data.get("data", {}).get("_meta")
    return None


def main():
    print(f"[AAVE_BASE_CENSUS] субграф {SUBGRAPH_ID[:16]}... (Aave v3 Base)")
    meta = fetch_indexing_status()
    if meta:
        print(f"[AAVE_BASE_CENSUS] indexed block={meta['block']['number']:,} hasIndexingErrors={meta['hasIndexingErrors']}")
    else:
        print("[AAVE_BASE_CENSUS] ! не удалось получить _meta — субграф недоступен или ID неверный")
        return

    addresses = fetch_borrowers()
    print(f"\n=== Aave v3 Base — ПЕРЕПИСЬ активных заёмщиков ===")
    print(f"уникальных заёмщиков (borrowedReservesCount>0): {len(addresses):,}")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({
        "subgraph_id": SUBGRAPH_ID,
        "indexed_block": meta["block"]["number"] if meta else None,
        "snapshot_ts": int(time.time()),
        "unique_active_borrowers": len(addresses),
        "addresses": addresses,
    }, open(OUT, "w"), indent=2)
    print(f"[write] {os.path.abspath(OUT)}")


if __name__ == "__main__":
    main()
