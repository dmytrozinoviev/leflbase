"""
Subgraph Sync — еженедельный импорт заёмщиков из The Graph.

Решает BUG-D1: borrow_scanner слышит только новые события с момента старта движка.
Исторические заёмщики (позиции открытые до запуска движка, без новых транзакций)
невидимы для движка и не могут быть ликвидированы.

The Graph содержит всех заёмщиков Aave v3 Base с момента деплоя.
Синк не требует RPC — только HTTPS POST к GraphQL endpoint.

Запускается в фоновом потоке из main.py.
Без THEGRAPH_API_KEY в .env — молча отключается.
Прогресс сохраняется в scanner_state['subgraph_sync_last_run'].
"""

import json
import time
import urllib.error
import urllib.request
from datetime import datetime

import db.database as db
from config import (
    THEGRAPH_API_KEY,
    THEGRAPH_SUBGRAPH_ID,
    SUBGRAPH_SYNC_INTERVAL_SEC,
)
from core.kill_switch import KILL_EVENT

GATEWAY_URL = (
    f"https://gateway.thegraph.com/api/{THEGRAPH_API_KEY}"
    f"/subgraphs/id/{THEGRAPH_SUBGRAPH_ID}"
)

_PAGE_SIZE   = 1000
_RETRY_MAX   = 5
_RETRY_DELAY = 5
_STATE_KEY   = "subgraph_sync_last_run"


def _gql(query: str) -> dict | None:
    if not THEGRAPH_API_KEY:
        return None
    payload = json.dumps({"query": query}).encode()
    req = urllib.request.Request(
        GATEWAY_URL,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "radar-bot/1.0"},
        method="POST",
    )
    for attempt in range(1, _RETRY_MAX + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
                if "errors" in data:
                    print(f"[SUBGRAPH_SYNC] GQL error: {data['errors']}")
                    return None
                return data
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print(f"[SUBGRAPH_SYNC] auth error {e.code} — check THEGRAPH_API_KEY")
                return None
            wait = _RETRY_DELAY * attempt
            print(f"[SUBGRAPH_SYNC] HTTP {e.code} (attempt {attempt}/{_RETRY_MAX}) — retry in {wait}s")
            time.sleep(wait)
        except Exception as e:
            wait = _RETRY_DELAY * attempt
            print(f"[SUBGRAPH_SYNC] error (attempt {attempt}/{_RETRY_MAX}): {e} — retry in {wait}s")
            time.sleep(wait)
    return None


def _fetch_borrowers() -> list[str]:
    """Пагинирует subgraph, возвращает все адреса с активным долгом."""
    addresses = []
    last_id = ""
    page = 0

    while not KILL_EVENT.is_set():
        query = f"""{{
          users(
            first: {_PAGE_SIZE},
            orderBy: id, orderDirection: asc,
            where: {{ borrowedReservesCount_gt: 0, id_gt: "{last_id}" }}
          ) {{ id }}
        }}"""

        data = _gql(query)
        if data is None:
            print(f"[SUBGRAPH_SYNC] fetch stopped at page {page} — GQL error")
            break

        users = data.get("data", {}).get("users", [])
        if not users:
            break

        batch = [u["id"] for u in users]
        addresses.extend(batch)
        last_id = batch[-1]
        page += 1

        if page % 10 == 0:
            print(f"[SUBGRAPH_SYNC] fetching... page {page} | {len(addresses):,} addresses")

        if len(users) < _PAGE_SIZE:
            break

        time.sleep(0.2)

    return addresses


def _insert(addresses: list[str]) -> int:
    """INSERT OR IGNORE — не перезаписывает существующие HF/debt данные.

    FIX-2026-05-14-P2: also push fresh-from-subgraph addresses for HF computation
    within minutes of the sync, instead of waiting up to
    position_refresh_worker._DEEP_SCAN_INTERVAL (7200s).
    Audit episode 0xd93c3c61 (May 14 02:50, never_scanned) is consistent with a
    borrower being subgraph-known but never queued — fix closes that gap.

    P0-C (proliv 2026-05-28): route fresh borrowers through the hf_batch lane
    (borrowers_queue → cheap Multicall3 HF), NOT directly into the breakdown lane.
    The old path (add_addresses → positions_queue) bulk-dumped up to 63,639 in a
    single call; backpressure checks qsize once at call start (≈0 here) so the whole
    universe bypassed the 5000/20000 caps → positions_queue bloated to ~65k → breakdown
    starved for hours (HOT liq_price p95 5.4h during the proliv). hf_batch HF-filters
    the universe cheaply and promotes only HF<1.30 to breakdown — same pattern the
    deep scan already uses (position_refresh_worker: "route through hf_batch instead
    of flooding breakdown directly").
    """
    from web3 import Web3
    from queues.borrowers_queue import (
        add_borrowers as _q_hf_batch,
        get_queue_depth as _q_depth,
        PRIORITY_COLD,
    )
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # Pre-filter against ALL known addresses (active + inactive) so we only queue
    # genuinely new ones. Using get_active_borrowers() here caused ~36k inactive
    # addresses to appear "fresh" every sync (they exist in DB but is_active=0).
    try:
        _known: set[str] = set(db.get_all_borrower_addresses())
    except Exception:
        _known = set()

    new = 0
    batch = []
    fresh: list[str] = []
    for addr in addresses:
        try:
            cs = Web3.to_checksum_address(addr)
        except Exception:
            continue
        batch.append(cs)
        if cs not in _known:
            fresh.append(cs)
        if len(batch) >= 500:
            new += db.insert_borrowers_bulk(batch, now)
            batch = []
    if batch:
        new += db.insert_borrowers_bulk(batch, now)

    if fresh:
        # F17b: chunked push with throttle — never bulk-dump the whole universe.
        # Each chunk is COLD priority so HOT/WARM producers always win; throttle when
        # the queue is bloated so we don't outrun hf_batch's ~2 req/s drain rate.
        try:
            _CHUNK = 1000
            for i in range(0, len(fresh), _CHUNK):
                chunk = fresh[i:i + _CHUNK]
                _q_hf_batch(chunk, priority=PRIORITY_COLD)
                while _q_depth() > 5000:
                    if KILL_EVENT.is_set():
                        break
                    time.sleep(5)
            print(f"[SUBGRAPH_SYNC] queued {len(fresh)} fresh borrowers → hf_batch (HF filter)")
        except Exception as _e:
            print(f"[SUBGRAPH_SYNC] queue fresh borrowers failed: {_e}")
    return new


def _commit_state_with_retry(ts: int, attempts: int = 5) -> bool:
    """Записать scanner_state с коротким retry на транзиентный sqlite-lock.

    insert уже прошёл (идемпотентен + fresh-фильтрован), поэтому повторять весь sync
    из-за провала 1-строчной записи state — расточительно: при следующем старте
    _fetch_borrowers() заново тянет ~63 платных GQL-страницы. Дешевле дожать запись.
    """
    for i in range(attempts):
        try:
            db.set_scanner_state(_STATE_KEY, str(ts))
            return True
        except Exception as e:
            print(f"[SUBGRAPH_SYNC] state write retry {i + 1}/{attempts}: {e}")
            time.sleep(1.0 * (i + 1))
    return False


def run_once() -> int:
    """Запустить один синк. Возвращает кол-во новых заёмщиков добавленных в DB."""
    if not THEGRAPH_API_KEY:
        print("[SUBGRAPH_SYNC] THEGRAPH_API_KEY не задан — синк отключён")
        return 0

    print(f"[SUBGRAPH_SYNC] start — subgraph {THEGRAPH_SUBGRAPH_ID[:16]}...")
    t0 = time.time()

    addresses = _fetch_borrowers()
    if not addresses:
        print("[SUBGRAPH_SYNC] no addresses returned — skipping DB insert")
        return 0

    fetch_sec = time.time() - t0
    new_count = _insert(addresses)
    total_sec = time.time() - t0

    # insert идемпотентен (INSERT OR IGNORE + fresh-фильтр против get_all_borrower_addresses),
    # поэтому надёжно фиксируем прогресс через retry — иначе провал 1-строчной записи
    # оставит last_run старым → следующий старт повторит полный платный fetch subgraph.
    if not _commit_state_with_retry(int(time.time())):
        print("[SUBGRAPH_SYNC] WARNING: state write failed after retries — next start may re-fetch")

    print(
        f"[SUBGRAPH_SYNC] done: {len(addresses):,} fetched in {fetch_sec:.1f}s | "
        f"+{new_count:,} new borrowers | total {total_sec:.1f}s"
    )
    return new_count


def subgraph_sync_worker():
    """
    Фоновый воркер — запускается в отдельном потоке из main.py.
    Первый запуск: сразу если с последнего синка прошло > SUBGRAPH_SYNC_INTERVAL_SEC.
    Затем ждёт интервал и повторяет.
    """
    if not THEGRAPH_API_KEY:
        print("[SUBGRAPH_SYNC] THEGRAPH_API_KEY не задан — воркер не запущен")
        return

    print(
        f"[SUBGRAPH_SYNC] worker started — interval={SUBGRAPH_SYNC_INTERVAL_SEC // 3600}h "
        f"({SUBGRAPH_SYNC_INTERVAL_SEC // 86400}d)"
    )

    _fail_backoff = 0   # P1-F11: растёт при провале run_once, сбрасывается на успехе

    while not KILL_EVENT.is_set():
        # Проверяем когда был последний синк
        last_run_str = db.get_scanner_state(_STATE_KEY)
        last_run = int(last_run_str) if last_run_str else 0
        since = time.time() - last_run
        next_in = SUBGRAPH_SYNC_INTERVAL_SEC - since

        if next_in > 0:
            print(
                f"[SUBGRAPH_SYNC] last run {since / 3600:.1f}h ago — "
                f"next in {next_in / 3600:.1f}h"
            )
            # Ждём до следующего запуска, просыпаясь каждые 60s для проверки KILL_EVENT
            waited = 0
            while waited < next_in and not KILL_EVENT.is_set():
                sleep_chunk = min(60, next_in - waited)
                time.sleep(sleep_chunk)
                waited += sleep_chunk
            if KILL_EVENT.is_set():
                break
        else:
            # Давно не синкали (или никогда) — запускаем сразу
            if last_run == 0:
                print("[SUBGRAPH_SYNC] no previous run — starting immediately")
            else:
                print(f"[SUBGRAPH_SYNC] overdue by {-next_in / 3600:.1f}h — starting now")

        if KILL_EVENT.is_set():
            break

        try:
            run_once()
            _fail_backoff = 0
        except Exception as e:
            # P1-F11: без backoff провал DB-write оставляет last_run старым → next_in<=0 →
            # немедленный повторный run_once → _fetch_borrowers() в hot-loop жжёт платную
            # TheGraph квоту (~63 GQL/проход), пока DB не оживёт. Ждём с ростом 5min→30min.
            _fail_backoff = min(_fail_backoff * 2 or 300, 1800)
            print(f"[SUBGRAPH_SYNC] run failed: {e} — backoff {_fail_backoff}s")
            waited = 0
            while waited < _fail_backoff and not KILL_EVENT.is_set():
                sleep_chunk = min(60, _fail_backoff - waited)
                time.sleep(sleep_chunk)
                waited += sleep_chunk
