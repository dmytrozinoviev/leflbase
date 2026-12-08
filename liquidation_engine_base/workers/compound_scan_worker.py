"""
Compound refresh worker (Phase B / B7, 2026-06-17) — TIERED, production-grade.

Mirrors the Aave COLD layer (position_refresh_worker tiers) for the ISOLATED Compound
watchlist. Replaces the earlier flat full-census scan (which hogged the shared cold pool
and gave ~60s freshness) with HF-proximity tiers + an admission filter:

    HOT        (hf < 1.02)         → refresh every 30 s
    MAINTAINED (1.02 ≤ hf < 1.10)  → refresh every 70 s
    OBSERVATION(1.10 ≤ hf < 1.30)  → refresh every 1800 s
    admission  (census not yet watchlisted) → rotating cheap scan to discover at-risk
    deep scan  (entire census)     → every COMPOUND_DEEP_SCAN_SEC as a backstop

Each refresh updates the isolated compound_watchlist + record cache (fresh liq_price,
colls_breakdown, base_debt_tokens, onchain_hf) AND:
  • precomputes calldata (presign-equivalent) into the record so the gate only signs,
  • maintains an asset→borrowers index so the WARM compound_hf_worker can wake the
    sniper on a move in ANY collateral (incl. non-dominant),
  • wakes the sniper (notify_update) when a position is freshly liquidatable.

The live Aave watchlist / borrowers_queue / breakdown are never touched (full isolation).
"""

from __future__ import annotations

import threading
import time

import config
import db.database as db
from cache import compound_record_cache as _crec
from cache import compound_watchlist as _cwl
from cache import compound_asset_index as _aidx
from cache.position_cache import Position, record_onchain_hf as _record_onchain_hf
from cache.price_cache import get_price as _get_price, notify_update as _notify_update
from cache import comet_price_cache as _cpx
from services.compound_positions_fetcher import COMPOUND_MARKETS
from core.adapters import registry as _adapters
from core.kill_switch import KILL_EVENT
# Variant A: isolated cold pool for Compound (separate budget from Aave). API-compatible.
from services.rpc_protocol_pool import (
    get_protocol_w3 as get_cold_w3,
    on_protocol_429 as on_cold_429,
)
from services.compound_positions_fetcher import CompoundPositionsFetcher

# ── tier cadences (mirror Aave position_refresh_worker) ──────────────────────────
_REFRESH_HOT_SEC   = float(getattr(config, "COMPOUND_REFRESH_HOT_SEC", 30.0))
_REFRESH_WARM_SEC  = float(getattr(config, "COMPOUND_REFRESH_WARM_SEC", 70.0))
_REFRESH_OBS_SEC   = float(getattr(config, "COMPOUND_REFRESH_OBS_SEC", 1800.0))
_HOT_HF            = 1.02
_MAINTAINED_HF     = 1.10
# Near-liq acceleration + emergency (Aave parity, 2026-06-18).
_NEAR_HF           = float(getattr(config, "COMPOUND_NEAR_HF", 1.005))
_NEAR_REFRESH_SEC  = float(getattr(config, "COMPOUND_NEAR_REFRESH_SEC", 5.0))
_EMERGENCY_AGE_SEC = float(getattr(config, "COMPOUND_EMERGENCY_AGE_SEC", 300.0))
_LOOP_SEC          = 5.0     # scheduler tick
_ADMISSION_BATCH   = 300     # un-watchlisted census scanned per loop (rotating)
_REFRESH_CAP       = 400     # max due watchlisted borrowers refreshed per loop
_STATS_LOG_SEC     = 50.0    # periodic [COMPOUND_REFRESH] heartbeat (mirrors Aave [REFRESH])

# borrower → collateral_symbol published (for precise eviction)
_published: dict[str, str] = {}
# borrower → last refresh epoch (tier cadence)
_last_refresh: dict[str, float] = {}
_lock = threading.Lock()
# rotating cursor over the census for admission scans
_adm_cursor = 0

_stats = {"watchlisted": 0, "refreshed": 0, "admitted": 0, "evicted": 0,
          "last_loop": 0.0, "errors": 0}
_last_stats_log = 0.0


def _watchlist_tiers() -> tuple:
    """(hot<1.02, maintained 1.02–1.10, observation 1.10+, liquidatable<1.0) from onchain_hf."""
    hot = maint = obs = liq = 0
    for bucket in _cwl.snapshot().values():
        for pos in bucket.values():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            if hf <= 0:
                obs += 1
                continue
            if hf < 1.0:
                liq += 1
            if hf < _HOT_HF:
                hot += 1
            elif hf < _MAINTAINED_HF:
                maint += 1
            else:
                obs += 1
    return hot, maint, obs, liq


def _make_fetcher() -> CompoundPositionsFetcher:
    return CompoundPositionsFetcher(get_cold_w3())


def _tier_due(borrower: str, hf: float, now: float) -> bool:
    """Is this watchlisted borrower due for an on-chain refresh given its HF tier?
    Mirrors Aave: near-liq acceleration at the line, emergency override for stale data."""
    age = now - _last_refresh.get(borrower, 0.0)
    # (D) emergency/watchdog — any watchlisted position stale beyond the cap is due,
    # regardless of tier (mirrors Aave Gate-9 emergency refresh).
    if age >= _EMERGENCY_AGE_SEC:
        return True
    # (C) near-liq acceleration — positions right at the line refresh faster than HOT.
    if 0.0 < hf < _NEAR_HF:
        return age >= _NEAR_REFRESH_SEC
    if hf < _HOT_HF:
        return age >= _REFRESH_HOT_SEC
    if hf < _MAINTAINED_HF:
        return age >= _REFRESH_WARM_SEC
    return age >= _REFRESH_OBS_SEC


def _publish(record: dict, borrower: str) -> bool:
    """Build/update a Compound Position from a fetcher record into the isolated
    watchlist + record cache + asset index. Returns True if liquidatable (hf<1)."""
    coll_symbol = record["collateral_symbol"]
    hf = float(record["health_factor"])
    liq_price = float(record["liq_price"])

    pos = Position(
        collateral_amount=float(record.get("collateral_tokens", 0.0) or 0.0),
        debt_amount=float(record.get("debt_usd", 0.0) or 0.0),
        liq_price=liq_price,
        collateral_asset=record["collateral_asset"],
        collateral_symbol=coll_symbol,
        debt_asset=record["debt_asset"],
        debt_symbol=record["debt_symbol"],
        liq_bonus=float(record.get("liq_bonus", 0.05) or 0.05),
        debt_liq_price=0.0,
        protocol="compound",
    )
    now = time.time()
    pos.liq_price_updated_at = now
    pos.liq_price_breakdown_at = now
    _record_onchain_hf(pos, hf, now)

    # Presign-equivalent: precompute calldata so the gate only signs (B9).
    try:
        adapter = _adapters.get_adapter("compound")
        record["pre_calldata"] = adapter.build_liquidation(record, borrower)
        record["pre_calldata_at"] = now
    except Exception:
        record["pre_calldata"] = None

    _crec.put(borrower, record)
    _cwl.add_position(coll_symbol, borrower, pos)
    # Asset index: this position's HF reacts to a price move in ANY of its collaterals.
    _aidx.set_borrower(borrower, list((record.get("colls_breakdown") or {}).keys()), coll_symbol)

    with _lock:
        prev = _published.get(borrower)
        if prev and prev != coll_symbol:
            _cwl.remove_position(prev, borrower)
        _published[borrower] = coll_symbol
        _last_refresh[borrower] = now
    return hf < 1.0


def _evict(borrower: str) -> None:
    with _lock:
        coll_symbol = _published.pop(borrower, None)
        _last_refresh.pop(borrower, None)
    if coll_symbol:
        _cwl.remove_position(coll_symbol, borrower)
    else:
        _cwl.remove_borrower_all(borrower)
    _aidx.remove_borrower(borrower)
    _crec.remove(borrower)


def evict_borrower(borrower: str) -> None:
    """Public eviction (discovery: AbsorbDebt / SupplyCollateral)."""
    _evict(borrower)


def _prices_warm() -> bool:
    """Cold-start guard: don't build/publish model-HF records until the core collateral
    price is plausibly seeded. A cold get_price(WETH) (~$1 during warm-up after restart)
    collapses healthy HF to ~0 → false-liquidatable records (incident 2026-06-17). Defense
    in depth: the SafetyGateFloor also blocks at fire-time, this keeps garbage out of the
    watchlist/DB in the first place."""
    from core.gates import price_sanity as _sanity
    return _sanity.is_sane("WETH", _get_price("WETH"))


def _refresh_comet_prices(fetcher) -> None:
    """B9-FIX: sample Comet's OWN feed prices (what isLiquidatable prices against) and pair
    each with the engine's price at the same instant → cache.comet_price_cache. Cheap
    (one multicall per market/loop); best-effort (never raises)."""
    for market_name in COMPOUND_MARKETS:
        try:
            prices = fetcher.read_comet_prices(market_name)
        except Exception:
            continue
        ts = time.time()
        for sym, comet_p in prices.items():
            try:
                _cpx.set_comet_price(sym, comet_p, _get_price(sym) or 0.0, ts)
            except Exception:
                pass


def _scan(fetcher, addresses: list) -> tuple:
    """Scan a set of borrowers; publish at-risk, evict recovered. Returns (fetcher, wake_assets)."""
    wake_assets: set = set()
    if not addresses:
        return fetcher, wake_assets
    try:
        results = fetcher.fetch_multi_user_positions(addresses)
    except Exception as e:
        _stats["errors"] += 1
        on_cold_429(e, fetcher.w3)   # G7: штраф тому клиенту, на котором упало
        return _make_fetcher(), wake_assets

    for borrower, recs in results.items():
        if recs:
            try:
                r = recs[0]
                liq = _publish(r, borrower)
                if liq:
                    wake_assets.add(r["collateral_symbol"])
                try:
                    db.upsert_protocol_borrower(
                        borrower, "compound",
                        hf=float(r["health_factor"]),
                        debt_usd=float(r.get("debt_usd", 0.0) or 0.0),
                        coll_usd=float(r.get("collateral_usd", 0.0) or 0.0),
                        is_liquidatable=1 if float(r["health_factor"]) < 1.0 else 0,
                    )
                except Exception:
                    pass
            except Exception:
                _stats["errors"] += 1
        else:
            with _lock:
                was_pub = borrower in _published
            if was_pub:
                _evict(borrower)
                _stats["evicted"] += 1
    return fetcher, wake_assets


def _due_watchlisted(now: float) -> list:
    """Watchlisted borrowers whose tier cadence is due, HOT-first, capped."""
    snap = _cwl.snapshot()
    due_hot, due_rest = [], []
    for coll, bucket in snap.items():
        for b, pos in bucket.items():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 2.0)
            if hf <= 0:
                hf = 2.0
            if _tier_due(b, hf, now):
                (due_hot if hf < _HOT_HF else due_rest).append(b)
    return (due_hot + due_rest)[:_REFRESH_CAP]


# ── Priority admission (Aave hf_batch parity, 2026-06-18) ────────────────────────
# Newly-DISCOVERED borrowers (WS push / poller) are HF-checked on the NEXT loop instead of
# waiting for the rotating admission to reach them (~1–3 min over the full census). Mirrors
# Aave: Borrow event → borrowers_queue → hf_batch → promote HF<1.30 to watchlist.
_priority_admit: set = set()
_priority_lock = threading.Lock()


def enqueue_priority_admit(addresses) -> None:
    """Called by discovery (WS/poller) — fast-track new borrowers to the next HF check."""
    if not addresses:
        return
    with _priority_lock:
        _priority_admit.update(addresses)


def _drain_priority(cap: int) -> list:
    with _priority_lock:
        if not _priority_admit:
            return []
        out = list(_priority_admit)[:cap]
        for a in out:
            _priority_admit.discard(a)
        return out


def _admission_slice(now: float) -> list:
    """Next rotating slice of census NOT yet watchlisted (cheap scan to discover at-risk)."""
    global _adm_cursor
    census = db.get_protocol_borrowers("compound", active_only=True)
    if not census:
        return []
    with _lock:
        watch = set(_published)
    fresh = [a for a in census if a not in watch]
    if not fresh:
        return []
    start = _adm_cursor % len(fresh)
    sl = fresh[start:start + _ADMISSION_BATCH]
    _adm_cursor = (start + _ADMISSION_BATCH) % max(1, len(fresh))
    return sl


def compound_refresh_worker() -> None:
    """Tiered refresh + admission scheduler (background daemon)."""
    print(f"[COMPOUND_REFRESH] started (HOT={_REFRESH_HOT_SEC}s/MAINT={_REFRESH_WARM_SEC}s/"
          f"OBS={_REFRESH_OBS_SEC}s, admission={_ADMISSION_BATCH}/loop)")
    fetcher = _make_fetcher()
    while not KILL_EVENT.is_set():
        t0 = time.time()
        try:
            # B9-FIX: keep Comet's own feed basis fresh for the gate's HF (no extra RPC budget
            # concern — one cheap multicall/market, isolated cold pool).
            _refresh_comet_prices(fetcher)

            # Cold-start guard: skip scanning until WETH price is plausibly seeded — avoids
            # publishing false-liquidatable records during the post-restart price warm-up.
            if not _prices_warm():
                if KILL_EVENT.wait(_LOOP_SEC):
                    break
                continue

            # Priority HF-check of freshly-discovered borrowers FIRST (Aave hf_batch parity) —
            # onboards a new at-risk borrower in ~1 loop (seconds) vs a full admission rotation.
            prio = _drain_priority(_REFRESH_CAP)
            fetcher, wake0 = _scan(fetcher, prio)
            _stats["priority"] = len(prio)

            due = _due_watchlisted(t0)
            fetcher, wake1 = _scan(fetcher, due)
            _stats["refreshed"] = len(due)

            adm = _admission_slice(t0)
            fetcher, wake2 = _scan(fetcher, adm)
            _stats["admitted"] = len(adm)

            for a in (wake0 | wake1 | wake2):
                try:
                    _notify_update(a)
                except Exception:
                    pass

            _stats["watchlisted"] = _cwl.count()
            _stats["last_loop"] = time.time()

            # Periodic heartbeat (parity with Aave [REFRESH] line) — observability.
            global _last_stats_log
            if time.time() - _last_stats_log >= _STATS_LOG_SEC:
                _last_stats_log = time.time()
                hot, maint, obs, liq = _watchlist_tiers()
                try:
                    census = len(db.get_protocol_borrowers("compound", active_only=True))
                except Exception:
                    census = -1
                print(f"[COMPOUND_REFRESH] watchlist={_stats['watchlisted']} "
                      f"hot={hot} maint={maint} obs={obs} liquidatable={liq} | "
                      f"records={_crec.count()} census={census} | "
                      f"refreshed={_stats['refreshed']} admitted={_stats['admitted']} "
                      f"priority={_stats.get('priority', 0)} "
                      f"evicted={_stats['evicted']} errors={_stats['errors']}")
        except Exception as e:
            _stats["errors"] += 1
            print(f"[COMPOUND_REFRESH] loop error: {e}")
        if KILL_EVENT.wait(max(0.5, _LOOP_SEC - (time.time() - t0))):
            break


def get_stats() -> dict:
    return dict(_stats)
