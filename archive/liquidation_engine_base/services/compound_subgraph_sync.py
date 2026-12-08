"""
Compound Subgraph Sync — ежедневный полный импорт census заёмщиков из The Graph.

Аналог services/subgraph_sync.py (Aave), но для Compound v3 (Comet) на Base.
Закрывает деградацию покрытия: compound_discovery (eth_getLogs-поллинг) слышит только
НОВЫЕ Withdraw-события вперёд + ~1ч оглядки, а изначальный census — замороженный seed.
Заёмщики, открывшие позицию до seed и без новых заёмов, невидимы движку. Subgraph
содержит ВСЕХ текущих заёмщиков Comet и переимпортируется ежедневно → census самозалечивается.

Источник: Messari "Compound V3 Arbitrum" был верифицирован 2026-06-17 (индексирует до
головы цепи, hasIndexingErrors=false) — Base-эквивалент ЕЩЁ НЕ НАЙДЕН (Phase 5, 2026-08-05,
см. COMPOUND_SUBGRAPH_ENABLED=False в config.py), поэтому COMPOUND_SUBGRAPH_ENABLED
выключен до отдельной сессии. Запрос — стандартная Messari-схема: Position(side=BORROWER,
balance>0) → account.id, отфильтровано по НАШИМ маркетам (native USDC + WETH comet) через
market_in. Только HTTPS, без RPC.

Reuses THEGRAPH_API_KEY (тот же ключ сети The Graph, что и Aave). Без ключа — молча off.
Запускается в фоновом потоке из main.py только при "compound" ∈ SUPPORTED_PROTOCOLS.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import config
import db.database as db
from config import THEGRAPH_API_KEY
from core.kill_switch import KILL_EVENT
from services.compound_positions_fetcher import COMPOUND_MARKETS, COLLATERAL_ADDRESSES

_SUBGRAPH_ID = getattr(config, "COMPOUND_THEGRAPH_SUBGRAPH_ID", "")
_INTERVAL = int(getattr(config, "COMPOUND_SUBGRAPH_SYNC_INTERVAL_SEC", 24 * 3600))
GATEWAY_URL = f"https://gateway.thegraph.com/api/{THEGRAPH_API_KEY}/subgraphs/id/{_SUBGRAPH_ID}"

_PAGE_SIZE = 1000
_RETRY_MAX = 5
_RETRY_DELAY = 5
_STATE_KEY = "compound_subgraph_sync_last_run"


def _our_market_ids() -> list[str]:
    """Messari market id for the BORROWER side = comet_address + base_token_address (lower,
    concatenated). Derived from COMPOUND_MARKETS so it tracks config, not a hardcoded list."""
    ids = []
    for m in COMPOUND_MARKETS.values():
        comet = m["comet_address"].lower()
        base = COLLATERAL_ADDRESSES.get(m["base_asset"], "")
        if base:
            ids.append(comet + base.lower()[2:])
    return ids


def _gql(query: str) -> dict | None:
    if not THEGRAPH_API_KEY or not _SUBGRAPH_ID:
        return None
    payload = json.dumps({"query": query}).encode()
    req = urllib.request.Request(
        GATEWAY_URL, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "radar-bot/1.0"},
        method="POST",
    )
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
                if "errors" in data:
                    print(f"[COMPOUND_SUBGRAPH] GQL error: {data['errors']}")
                    return None
                return data
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print(f"[COMPOUND_SUBGRAPH] auth error {e.code} — check THEGRAPH_API_KEY")
                return None
            wait = _RETRY_DELAY * attempt
            print(f"[COMPOUND_SUBGRAPH] HTTP {e.code} (attempt {attempt}/{_RETRY_MAX}) — retry in {wait}s")
            time.sleep(wait)
        except Exception as e:
            wait = _RETRY_DELAY * attempt
            print(f"[COMPOUND_SUBGRAPH] error (attempt {attempt}/{_RETRY_MAX}): {e} — retry in {wait}s")
            time.sleep(wait)
    return None


def _fetch_borrowers() -> list[str]:
    """Paginate the subgraph, return unique addresses with live base debt in OUR markets."""
    market_filter = json.dumps(_our_market_ids())  # ["0x..","0x.."]
    seen: set[str] = set()
    last_id = ""
    page = 0
    while not KILL_EVENT.is_set():
        query = f"""{{
          positions(
            first: {_PAGE_SIZE},
            orderBy: id, orderDirection: asc,
            where: {{ side: BORROWER, balance_gt: 0, market_in: {market_filter}, id_gt: "{last_id}" }}
          ) {{ id account {{ id }} }}
        }}"""
        data = _gql(query)
        if data is None:
            print(f"[COMPOUND_SUBGRAPH] fetch stopped at page {page} — GQL error")
            break
        positions = data.get("data", {}).get("positions", [])
        if not positions:
            break
        for p in positions:
            acc = (p.get("account") or {}).get("id")
            if acc:
                seen.add(acc)
        last_id = positions[-1]["id"]
        page += 1
        if page % 10 == 0:
            print(f"[COMPOUND_SUBGRAPH] fetching... page {page} | {len(seen):,} borrowers")
        if len(positions) < _PAGE_SIZE:
            break
        time.sleep(0.2)
    return list(seen)


def run_once() -> int:
    if not THEGRAPH_API_KEY or not _SUBGRAPH_ID:
        print("[COMPOUND_SUBGRAPH] THEGRAPH_API_KEY/subgraph не задан — синк отключён")
        return 0
    print(f"[COMPOUND_SUBGRAPH] start — subgraph {_SUBGRAPH_ID[:16]}... markets={len(_our_market_ids())}")
    t0 = time.time()
    addresses = _fetch_borrowers()
    if not addresses:
        print("[COMPOUND_SUBGRAPH] no borrowers returned — skipping DB write")
        return 0
    written = db.upsert_protocol_borrowers_bulk(addresses, "compound")
    for i in range(5):
        try:
            db.set_scanner_state(_STATE_KEY, str(int(time.time())))
            break
        except Exception as e:
            print(f"[COMPOUND_SUBGRAPH] state write retry {i + 1}/5: {e}")
            time.sleep(1.0 * (i + 1))
    print(f"[COMPOUND_SUBGRAPH] done: {len(addresses):,} borrowers, {written:,} census rows "
          f"in {time.time() - t0:.1f}s")
    return written


def compound_subgraph_sync_worker() -> None:
    """Background daemon — daily full census import. Mirrors subgraph_sync_worker (Aave)."""
    if not getattr(config, "COMPOUND_SUBGRAPH_ENABLED", True) or not THEGRAPH_API_KEY or not _SUBGRAPH_ID:
        print("[COMPOUND_SUBGRAPH] disabled (flag / no API key / no subgraph id) — worker not started")
        return
    print(f"[COMPOUND_SUBGRAPH] worker started — interval={_INTERVAL // 3600}h")
    _fail_backoff = 0
    while not KILL_EVENT.is_set():
        last_run = int(db.get_scanner_state(_STATE_KEY) or 0)
        next_in = _INTERVAL - (time.time() - last_run)
        if next_in > 0:
            print(f"[COMPOUND_SUBGRAPH] last run {(time.time() - last_run) / 3600:.1f}h ago — next in {next_in / 3600:.1f}h")
            waited = 0.0
            while waited < next_in and not KILL_EVENT.is_set():
                chunk = min(60, next_in - waited)
                time.sleep(chunk)
                waited += chunk
            if KILL_EVENT.is_set():
                break
        else:
            print("[COMPOUND_SUBGRAPH] no previous run — starting immediately" if last_run == 0
                  else f"[COMPOUND_SUBGRAPH] overdue by {-next_in / 3600:.1f}h — starting now")
        if KILL_EVENT.is_set():
            break
        try:
            run_once()
            _fail_backoff = 0
        except Exception as e:
            _fail_backoff = min(_fail_backoff * 2 or 300, 1800)
            print(f"[COMPOUND_SUBGRAPH] run failed: {e} — backoff {_fail_backoff}s")
            waited = 0.0
            while waited < _fail_backoff and not KILL_EVENT.is_set():
                chunk = min(60, _fail_backoff - waited)
                time.sleep(chunk)
                waited += chunk
