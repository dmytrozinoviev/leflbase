"""
Compound attack-window refresh (Phase B / full-parity, 2026-06-18).

Aave parity: the analog of attack_window_refresh_worker. Keeps the NEAR-liquidation
Compound positions (onchain_hf < COMPOUND_ATTACK_WINDOW) fresh at a high cadence
(~COMPOUND_ATTACK_REFRESH_SEC) by re-reading them on-chain on a DEDICATED keep-alive
endpoint (rpc_protocol_pool.get_attack_w3) that is NOT throttled by the protocol cold
ring — so a census/admission burst on the throttled pool can never starve near-liq
liq_price freshness (the exact gap vs Aave, which uses a dedicated keep-alive provider for
this — see workers/attack_window_refresh_worker.py, currently publicnode with base.org fallback).

Each sweep: pick the lowest-HF watchlisted borrowers (cap COMPOUND_ATTACK_CAP), re-fetch
their Comet positions, and republish via the scan worker's _publish (refreshes onchain_hf,
liq_price, colls_breakdown, pre_calldata, liq_price_updated_at=now) + wake the sniper on a
freshly-liquidatable one. Recovered positions (no debt / healthy) are evicted.

Result: near-liq liq_price age ~8s (vs HOT tier 30s) → the SafetyGateFloor stale-gate and
the sniper see fresh data, closing the Aave freshness parity gap.
"""

from __future__ import annotations

import time

import config
from cache import compound_watchlist as _cwl
from core.kill_switch import KILL_EVENT
from cache.price_cache import notify_update as _notify_update
from services.rpc_protocol_pool import get_attack_w3
from services.compound_positions_fetcher import CompoundPositionsFetcher
# Reuse the scan worker's publish/evict (single source of truth for watchlist mutations).
import workers.compound_scan_worker as _feeder

_WINDOW = float(getattr(config, "COMPOUND_ATTACK_WINDOW", 1.10))
_SWEEP_SEC = float(getattr(config, "COMPOUND_ATTACK_REFRESH_SEC", 8.0))
_CAP = int(getattr(config, "COMPOUND_ATTACK_CAP", 60))


def _select_near_liq(now: float) -> list[str]:
    """Lowest-HF watchlisted borrowers under the attack window, HF-ascending, capped."""
    cand: list[tuple[float, str]] = []
    for bucket in _cwl.snapshot().values():
        for borrower, pos in bucket.items():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            if 0.0 < hf < _WINDOW or hf <= 0.0:   # hf<=0 = unknown → also worth a fresh read
                cand.append((hf if hf > 0 else 1e-9, borrower))
    cand.sort(key=lambda x: x[0])
    # dedupe preserving order (a borrower can sit in >1 collateral bucket)
    seen: set = set()
    out: list[str] = []
    for _hf, b in cand:
        if b not in seen:
            seen.add(b)
            out.append(b)
        if len(out) >= _CAP:
            break
    return out


def compound_attack_refresh_worker() -> None:
    """High-cadence near-liq refresh on the dedicated keep-alive endpoint (un-throttled)."""
    print(f"[COMPOUND_ATTACK] started — window HF<{_WINDOW}, cadence {_SWEEP_SEC}s, cap {_CAP} "
          f"(dedicated keep-alive, isolated from cold ring)")
    fetcher = CompoundPositionsFetcher(get_attack_w3(), skip_throttle=True)
    while not KILL_EVENT.is_set():
        t0 = time.time()
        try:
            cand = _select_near_liq(t0)
            if cand:
                try:
                    results = fetcher.fetch_multi_user_positions(cand)
                except Exception:
                    # rotate the keep-alive endpoint and rebuild the fetcher
                    fetcher = CompoundPositionsFetcher(get_attack_w3(rotate=True), skip_throttle=True)
                    results = {}
                wake: set = set()
                refreshed = 0
                for borrower, recs in results.items():
                    try:
                        if recs:
                            if _feeder._publish(recs[0], borrower):
                                wake.add(recs[0]["collateral_symbol"])
                            refreshed += 1
                        else:
                            _feeder._evict(borrower)
                    except Exception:
                        pass
                for a in wake:
                    try:
                        _notify_update(a)
                    except Exception:
                        pass
        except Exception as e:
            print(f"[COMPOUND_ATTACK] loop error: {e}")
        # cadence-controlled (this worker self-limits; the endpoint is un-throttled)
        if KILL_EVENT.wait(max(1.0, _SWEEP_SEC - (time.time() - t0))):
            break
