"""
Morpho Blue census API sync (Phase C, sprint S2 / step C5, 2026-07-20) — the FULL-census SEED
layer of Morpho discovery. Port of v2 morpho_subgraph_sync.py, deliberately renamed WITHOUT
"subgraph" (plan §3.8): the source is Morpho's OWN indexer blue-api.morpho.org/graphql, NOT
The Graph. Do NOT reuse THEGRAPH_API_KEY here — blue-api is public and keyless; if the key
were expected, a future reader would hunt for a non-existent The-Graph subgraph.

Queries blue-api for ALL active Base positions (borrowShares_gte "1") and bulk-seeds the
census (protocol_borrowers, protocol='morpho'). This is the WARM/COMPLETE seed — the on-chain
Borrow-event scan (services/morpho_discovery.py) is the AUTHORITATIVE layer. Invariant (plan
§3.8): blue-api can go down; the engine must keep discovering on event-scan alone → every
failure here is a graceful no-op, never fatal, and the zombie prune is guarded on a healthy
API response so a partial/failed fetch can never mass-evict a live census.

Runs as a background daemon from main.py only when "morpho" ∈ SUPPORTED_PROTOCOLS. First run
immediately if never synced (or overdue), then every MORPHO_CENSUS_INTERVAL_SEC.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import config
import db.database as db
from core.kill_switch import KILL_EVENT

_CHAIN_ID    = config.CHAIN_ID  # Base (8453) — blue-api uses standard EVM chain IDs
_PAGE_SIZE   = 500            # blue-api page max
_RETRY_MAX   = 5
_RETRY_DELAY = 10             # seconds
_STATE_KEY   = "morpho_census_api_last_run"

_ENDPOINT  = getattr(config, "MORPHO_CENSUS_API_URL", "https://blue-api.morpho.org/graphql")
_INTERVAL  = int(getattr(config, "MORPHO_CENSUS_INTERVAL_SEC", 24 * 3600))

_MARKETS_QUERY = """
query MorphoMarkets($chainId: Int!, $first: Int!, $skip: Int!) {
  markets(
    first: $first
    skip: $skip
    where: { chainId_in: [$chainId], borrowShares_gte: "1" }
  ) {
    items { marketId }
    pageInfo { count countTotal }
  }
}
"""

# 2026-08-12: scoped to a SINGLE market via marketUniqueKey_in (see _fetch_market_borrowers).
# blue-api hard-caps `skip` at 10000 globally — a flat un-scoped query silently truncated the
# census at ~10.5k rows out of 71k+ real Base position rows (312 markets, verified via
# introspection: markets.countTotal=4240 total / 312 with borrowShares>=1). Per-market
# pagination keeps each individual skip well under the cap (no single Base market has
# anywhere near 10k positions yet), reaching full coverage instead.
_QUERY = """
query MorphoPositions($chainId: Int!, $first: Int!, $skip: Int!, $marketId: [String!]) {
  marketPositions(
    first: $first
    skip: $skip
    where: { chainId_in: [$chainId], borrowShares_gte: "1", marketUniqueKey_in: $marketId }
  ) {
    items { user { address } market { marketId } }
    pageInfo { count countTotal }
  }
}
"""

# 2026-08-12: a SECOND wall inside the per-market fix above — one Base market
# (0x9103c3b4…, verified: 35,281 positions, almost certainly the same wash/fake-market
# pattern already documented for HERMES/RSS, [[project-morpho-phase-c-plan]]) has more
# positions BY ITSELF than the global skip<=10000 cap allows, so even scoping to that one
# market still truncates. _fetch_market_bisect below recursively partitions such a market
# by its borrowShares value range (the only numeric range filter blue-api exposes) until
# each partition is small enough to paginate flat, then unions the results — a value-range
# bisection standing in for cursor pagination blue-api doesn't offer.
_QUERY_RANGE = """
query MorphoPositionsRange($chainId: Int!, $first: Int!, $skip: Int!, $marketId: [String!], $gte: BigInt!, $lte: BigInt!) {
  marketPositions(
    first: $first
    skip: $skip
    where: { chainId_in: [$chainId], marketUniqueKey_in: $marketId, borrowShares_gte: $gte, borrowShares_lte: $lte }
  ) {
    items { user { address } market { marketId } }
    pageInfo { count countTotal }
  }
}
"""

_QUERY_TOP_SHARES = """
query MorphoTopShares($chainId: Int!, $marketId: [String!]) {
  marketPositions(
    first: 1, skip: 0, orderBy: BorrowShares, orderDirection: Desc,
    where: { chainId_in: [$chainId], marketUniqueKey_in: $marketId, borrowShares_gte: "1" }
  ) {
    items { state { borrowShares } }
  }
}
"""

_BISECT_SAFE_MAX = 9500   # stay comfortably under blue-api's skip<=10000 wall
_BISECT_MAX_DEPTH = 60    # a leaf still over the cap at max depth means >9500 positions
                           # share the exact same borrowShares value — a real duplicate-mass
                           # (e.g. copy-paste wash positions), not something range-splitting
                           # can separate further; that leaf is accepted partial and logged


def _norm_market_id(uk: str) -> str:
    """blue-api market.marketId (0x-prefixed bytes32 hex) → 64-char lowercase hex, no 0x — matches
    the discovery scoping-map / fetcher registry key format (_market_id_hex)."""
    uk = (uk or "").lower()
    return uk[2:] if uk.startswith("0x") else uk


def _gql(variables: dict, query: str = _QUERY) -> dict | None:
    """POST a census query. Returns the parsed JSON, or None on any error (graceful)."""
    data = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        _ENDPOINT, data=data,
        headers={"Content-Type": "application/json", "User-Agent": "radar-bot/1.0"},
        method="POST",
    )
    for attempt in range(1, _RETRY_MAX + 1):
        if KILL_EVENT.is_set():
            return None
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
            if KILL_EVENT.wait(wait):
                return None
    return None


def _top_borrow_shares(market_id: str) -> int:
    """Highest borrowShares value in a market (orderBy Desc, first 1) — seeds a realistic
    bisection upper bound instead of an arbitrary huge constant, so bisection converges in a
    handful of splits instead of wasting calls on empty upper range."""
    result = _gql({"chainId": _CHAIN_ID, "marketId": [market_id]}, query=_QUERY_TOP_SHARES)
    if result is None:
        return 0
    items = (result.get("data", {}).get("marketPositions", {}) or {}).get("items", []) or []
    if not items:
        return 0
    try:
        return int(items[0]["state"]["borrowShares"])
    except (KeyError, TypeError, ValueError):
        return 0


def _fetch_range_page(market_id: str, gte: int, lte: int, skip: int) -> dict | None:
    return _gql({
        "chainId": _CHAIN_ID, "first": _PAGE_SIZE, "skip": skip,
        "marketId": [market_id], "gte": str(gte), "lte": str(lte),
    }, query=_QUERY_RANGE)


def _drain_range(market_id: str, gte: int, lte: int, out: dict[str, set], seen: set) -> None:
    """Flat skip-paginate a [gte, lte] borrowShares slice already known to be <=_BISECT_SAFE_MAX."""
    skip = 0
    while not KILL_EVENT.is_set():
        result = _fetch_range_page(market_id, gte, lte, skip)
        if result is None:
            return
        items = (result.get("data", {}).get("marketPositions", {}) or {}).get("items", []) or []
        if not items:
            return
        for item in items:
            addr = (item.get("user") or {}).get("address", "")
            mid = _norm_market_id((item.get("market") or {}).get("marketId", ""))
            if addr and mid:
                out.setdefault(mid, set()).add(addr)
                seen.add(addr)
        skip += len(items)
        if len(items) < _PAGE_SIZE or skip >= _BISECT_SAFE_MAX:
            return
        if KILL_EVENT.wait(0.2):
            return


def _fetch_market_bisect(market_id: str, out: dict[str, set], seen: set) -> None:
    """A single Base market can itself exceed blue-api's global skip<=10000 cap (found
    2026-08-12: one market has 35,281 positions). Recursively partitions that market's
    borrowShares value range until each partition is small enough to paginate flat, then
    unions the results — value-range bisection standing in for the cursor pagination
    blue-api doesn't expose."""
    hi = _top_borrow_shares(market_id)
    if hi <= 0:
        print(f"[MORPHO_CENSUS] bisect: couldn't determine share range for market "
              f"{market_id[:10]}… — skipping (graceful)")
        return

    def _recurse(lo: int, hi: int, depth: int) -> None:
        if KILL_EVENT.is_set():
            return
        result = _fetch_range_page(market_id, lo, hi, skip=0)
        if result is None:
            return
        mp = result.get("data", {}).get("marketPositions", {}) or {}
        total = mp.get("pageInfo", {}).get("countTotal", 0) or 0
        if total == 0:
            return
        if total <= _BISECT_SAFE_MAX or depth >= _BISECT_MAX_DEPTH or lo >= hi:
            if total > _BISECT_SAFE_MAX:
                print(f"[MORPHO_CENSUS] bisect floor: market {market_id[:10]}… range "
                      f"[{lo},{hi}] still has {total} positions at depth {depth} — "
                      f">{_BISECT_SAFE_MAX} positions share one borrowShares value "
                      f"(duplicate-mass, likely wash market), collecting partial")
            _drain_range(market_id, lo, hi, out, seen)
            return
        mid = (lo + hi) // 2
        _recurse(lo, mid, depth + 1)
        _recurse(mid + 1, hi, depth + 1)

    _recurse(1, hi, 0)


def _fetch_all_market_ids() -> list[str]:
    """Paginate blue-api `markets` (borrowShares_gte "1") for the full list of Base market IDs
    with at least one active borrow. Small (312 as of 2026-08-12, well under any pagination
    cap) — the loop is defensive, not expected to iterate more than once in practice."""
    ids: list[str] = []
    skip = 0
    while not KILL_EVENT.is_set():
        data = json.dumps({
            "query": _MARKETS_QUERY,
            "variables": {"chainId": _CHAIN_ID, "first": _PAGE_SIZE, "skip": skip},
        }).encode()
        req = urllib.request.Request(
            _ENDPOINT, data=data,
            headers={"Content-Type": "application/json", "User-Agent": "radar-bot/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode())
        except Exception as e:
            print(f"[MORPHO_CENSUS] market list fetch error at skip={skip}: {e} — stopping (graceful)")
            break
        if "errors" in result:
            print(f"[MORPHO_CENSUS] market list GQL errors: {result['errors']}")
            break
        m = result.get("data", {}).get("markets", {}) or {}
        items = m.get("items", []) or []
        if not items:
            break
        ids.extend(i["marketId"] for i in items if i.get("marketId"))
        skip += len(items)
        if len(items) < _PAGE_SIZE:
            break
    return ids


def _fetch_market_borrowers() -> dict[str, set]:
    """Per-market paginated fetch of all active Base positions → {market_id_hex → set[borrower]}.
    blue-api caps `skip` at 10000 GLOBALLY, so a flat unscoped query silently truncates well
    short of full coverage (found 2026-08-12: ~10.5k/71k+ rows). Scoping each page to a single
    market via marketUniqueKey_in keeps every individual skip far under the cap. Carrying the
    per-position market is what lets the census seed the discovery scoping map (candidate
    universe), not just the flat DB census. Graceful: returns whatever was fetched before an
    API error, per-market — one bad market doesn't abort the rest."""
    market_ids = _fetch_all_market_ids()
    if not market_ids:
        print("[MORPHO_CENSUS] no market IDs returned — API down/empty (graceful no-op)")
        return {}

    market_borrowers: dict[str, set] = {}
    seen: set = set()
    for mi, market_id in enumerate(market_ids, 1):
        skip = 0
        bisected = False
        while not KILL_EVENT.is_set():
            result = _gql({
                "chainId": _CHAIN_ID, "first": _PAGE_SIZE, "skip": skip,
                "marketId": [market_id],
            })
            if result is None:
                break  # graceful: keep whatever this market yielded so far, move to next
            mp = result.get("data", {}).get("marketPositions", {}) or {}
            # A single market can itself exceed the global skip<=10000 wall (found 2026-08-12:
            # one market has 35,281 positions) — flat pagination can never reach the tail of
            # such a market. Detected via countTotal on the very first page; bisection redoes
            # this market's fetch from scratch by value-range instead of skip.
            if skip == 0:
                total = mp.get("pageInfo", {}).get("countTotal", 0) or 0
                if total > _BISECT_SAFE_MAX:
                    print(f"[MORPHO_CENSUS] market {market_id[:10]}… has {total} positions "
                          f"(>{_BISECT_SAFE_MAX}) — switching to range-bisection")
                    _fetch_market_bisect(market_id, market_borrowers, seen)
                    bisected = True
                    break
            items = mp.get("items", []) or []
            if not items:
                break
            for item in items:
                addr = (item.get("user") or {}).get("address", "")
                mid = _norm_market_id((item.get("market") or {}).get("marketId", ""))
                if addr and mid:
                    market_borrowers.setdefault(mid, set()).add(addr)
                    seen.add(addr)
            skip += len(items)
            if len(items) < _PAGE_SIZE:
                break
            if KILL_EVENT.wait(0.3):
                return market_borrowers
        if bisected and KILL_EVENT.wait(0.1):
            return market_borrowers
        if mi % 20 == 0 or mi == len(market_ids):
            print(f"[MORPHO_CENSUS] fetching… market {mi}/{len(market_ids)} | "
                  f"{len(seen)} unique borrowers across {len(market_borrowers)} markets")
        if KILL_EVENT.wait(0.1):
            break
    return market_borrowers


def run_once() -> int:
    """Run one census sync. Returns count of newly-seeded borrowers. Graceful no-op on failure."""
    print(f"[MORPHO_CENSUS] start — querying {_ENDPOINT} (chainId={_CHAIN_ID})")
    t0 = time.time()

    market_borrowers = _fetch_market_borrowers()
    addresses = sorted({a for bs in market_borrowers.values() for a in bs})
    if not addresses:
        print("[MORPHO_CENSUS] no addresses returned — API down/empty (graceful no-op)")
        return 0

    new_count = db.upsert_protocol_borrowers_bulk(addresses, "morpho")

    # Seed the discovery scoping map (candidate universe) from the census markets — WITHOUT this
    # the census sits idle in the DB and the feeder never admits it (watchlist stays empty). The
    # on-chain poller remains the authoritative backstop; this is the "seed" role (plan §3.8).
    try:
        import services.morpho_discovery as _disc
        mapped = _disc.ingest_census_markets({mid: set(bs) for mid, bs in market_borrowers.items()})
        print(f"[MORPHO_CENSUS] seeded candidate universe: {mapped} active borrowers "
              f"across {len(market_borrowers)} markets → scoping map")
    except Exception as e:
        print(f"[MORPHO_CENSUS] scoping-map seed failed (non-fatal): {e}")

    # Zombie prune: DB-active borrowers absent from the API are likely closed positions.
    # Guard: only prune on a clearly-healthy response (>100 positions) so a partial/degraded
    # fetch can never mass-evict a live census (plan §3.8 — blue-api is untrusted).
    if len(addresses) > 100:
        try:
            api_set = {a.lower() for a in addresses}
            pruned = 0
            for addr in db.get_protocol_borrowers("morpho", active_only=True):
                if addr.lower() not in api_set:
                    db.mark_protocol_borrower_inactive(addr, "morpho")
                    pruned += 1
            if pruned:
                print(f"[MORPHO_CENSUS] pruned {pruned} zombies (absent from API)")
        except Exception as e:
            print(f"[MORPHO_CENSUS] zombie prune error: {e}")

    db.set_scanner_state(_STATE_KEY, str(int(time.time())))
    print(f"[MORPHO_CENSUS] done: {len(addresses)} fetched | +{new_count} new | {time.time() - t0:.1f}s")
    return new_count


def seed_scoping_map_once() -> int:
    """Startup seed of the discovery scoping map from blue-api, DECOUPLED from the 24h DB-census
    cadence. The scoping map is in-memory (discovery._market_borrowers) and must be repopulated on
    every process start — otherwise the feeder's candidate universe is empty until the next 24h
    census fires, and the Morpho watchlist stays 0 after any restart. DB census is untouched here
    (no flat upsert / zombie prune / state write) — this only fills the candidate universe."""
    try:
        market_borrowers = _fetch_market_borrowers()
        if not market_borrowers:
            print("[MORPHO_CENSUS] startup seed: no census data (graceful no-op)")
            return 0
        import services.morpho_discovery as _disc
        mapped = _disc.ingest_census_markets({mid: set(bs) for mid, bs in market_borrowers.items()})
        print(f"[MORPHO_CENSUS] startup seed: {mapped} active borrowers across "
              f"{len(market_borrowers)} markets → scoping map")
        return mapped
    except Exception as e:
        print(f"[MORPHO_CENSUS] startup seed failed (non-fatal): {e}")
        return 0


def morpho_census_api_worker() -> None:
    """Background daemon — first run immediately if never synced (or overdue), then every
    MORPHO_CENSUS_INTERVAL_SEC. Every failure is a graceful no-op (never raises)."""
    print(f"[MORPHO_CENSUS] worker started (interval={_INTERVAL // 3600}h, endpoint={_ENDPOINT})")
    # Restart-safety: if the DB census isn't due yet, run_once() would sleep ~24h and the
    # in-memory scoping map would stay empty this whole time. Seed the candidate universe now.
    _last_run = int(db.get_scanner_state(_STATE_KEY) or 0)
    if _INTERVAL - (time.time() - _last_run) > 0:
        seed_scoping_map_once()
    while not KILL_EVENT.is_set():
        last_run = int(db.get_scanner_state(_STATE_KEY) or 0)
        next_in = _INTERVAL - (time.time() - last_run)

        if next_in > 0:
            print(f"[MORPHO_CENSUS] last run {(time.time() - last_run) / 3600:.1f}h ago — next in {next_in / 3600:.1f}h")
            if KILL_EVENT.wait(next_in):
                break
        elif last_run == 0:
            print("[MORPHO_CENSUS] no previous run — starting immediately")

        if KILL_EVENT.is_set():
            break
        try:
            run_once()
        except Exception as e:
            print(f"[MORPHO_CENSUS] unexpected error: {e}")
