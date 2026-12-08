"""
Morpho attack-window refresh (Phase C / S4 / C8, 2026-07-20).

Aave/Compound parity: the analog of attack_window_refresh_worker / compound_attack_refresh.
Keeps the NEAR-liquidation Morpho positions (onchain_hf < MORPHO_ATTACK_WINDOW) fresh at a high
cadence (~MORPHO_ATTACK_REFRESH_SEC) by re-reading them on a DEDICATED keep-alive endpoint
(rpc_protocol_pool.get_attack_w3) that is NOT throttled by the protocol cold ring — so a
census/admission burst on the throttled pool can never starve near-liq liq_price freshness.

Each sweep: pick the lowest-HF watchlisted borrowers (cap MORPHO_ATTACK_CAP), re-fetch their
Morpho positions (scoped to the markets discovery mapped them into), and republish via the scan
worker's _publish (refreshes onchain_hf, liq_price, oracle_price, pre_calldata,
liq_price_updated_at=now) + wake the sniper on a freshly-liquidatable one. Recovered / repaid
positions (no borrow) are evicted.

Result: near-liq liq_price age ~8s (vs HOT tier 30s) → the SafetyGateFloor stale-gate, the
per-market oracle cache and the sniper see fresh data, closing the Aave freshness parity gap.
"""

from __future__ import annotations

import time

import config
from cache import morpho_watchlist as _mwl
from core.kill_switch import KILL_EVENT
from services import progress_watch as _progress
from cache.price_cache import notify_update as _notify_update
from services.rpc_protocol_pool import get_attack_w3, attack_endpoint_name
from services.morpho_positions_fetcher import MorphoPositionsFetcher
# Reuse the scan worker's publish/evict + scoping (single source of truth for watchlist mutations).
import workers.morpho_scan_worker as _feeder

_WINDOW = float(getattr(config, "MORPHO_ATTACK_WINDOW", 1.10))
_SWEEP_SEC = float(getattr(config, "MORPHO_ATTACK_REFRESH_SEC", 8.0))
_CAP = int(getattr(config, "MORPHO_ATTACK_CAP", 60))
_STATS_LOG_SEC = 300.0   # heartbeat [MORPHO_ATTACK]

# R1 RPC-ревизии (docs/2026-09-27_RPC_REVISION.md §1.2): с 28.08 каждый проход падал на
# mainnet.base.org, исключение глоталось, в лог не попадало ничего — месяц «работает» было
# неотличимо от «молчит». Счётчики ниже — накопительные с запуска; heartbeat печатает и
# окно с прошлой строки, и итог.
#   sweeps    — проходы, где были кандидаты (пустой вотчлист проходом не считается);
#   ok/failed — проход дочитан / оборван исключением фетчера;
#   published — записей обновлено в вотчлисте; liq — из них ликвидируемых (hf<1);
#   evicted / held — выкинуто (долга нет) / оставлено как непрочитанное (P0-1).
_stats: dict = {"sweeps": 0, "ok": 0, "failed": 0, "published": 0, "liq": 0,
                "evicted": 0, "held": 0, "rotations": 0}


def _select_near_liq(now: float) -> list[str]:
    """Lowest-HF watchlisted borrowers under the attack window, HF-ascending, capped.
    B1: HF — `_feeder.tier_hf` (с флагом MORPHO_TIER_BY_LIVE_HF — min с живым HF модели),
    так что позиция, ушедшая под 1 по живой цене при старой записи, встаёт первой."""
    cand: list[tuple[float, str]] = []
    for bucket in _mwl.snapshot().values():
        for borrower, pos in bucket.items():
            hf = _feeder.tier_hf(borrower, pos)
            if 0.0 < hf < _WINDOW or hf <= 0.0:   # hf<=0 = unknown → also worth a fresh read
                cand.append((hf if hf > 0 else 1e-9, borrower))
    cand.sort(key=lambda x: x[0])
    seen: set = set()
    out: list[str] = []
    for _hf, b in cand:
        if b not in seen:
            seen.add(b)
            out.append(b)
        if len(out) >= _CAP:
            break
    return out


def _log_failure(ep: str, exc: Exception) -> None:
    """Первые 5 ошибок — каждую, дальше каждую 20-ю (как `[FLASHBLOCKS] poll error #N`)."""
    n = _stats["failed"]
    if n <= 5 or n % 20 == 0:
        print(f"[MORPHO_ATTACK] sweep error #{n} on {ep}: {type(exc).__name__}: "
              f"{str(exc)[:80]} → rotate to {attack_endpoint_name()}")


def _sweep(fetcher: MorphoPositionsFetcher, now: float) -> MorphoPositionsFetcher:
    """Один проход. Возвращает фетчер для следующего прохода — новый на ДРУГОМ эндпоинте,
    если этот оборвался."""
    cand = _select_near_liq(now)
    if not cand:
        return fetcher
    addr_set = set(cand)
    scoped = {mid: (bs & addr_set) for mid, bs in _feeder._scoping_map().items()}
    scoped = {mid: bs for mid, bs in scoped.items() if bs}
    if not scoped:
        return fetcher
    _stats["sweeps"] += 1
    # KT (02.11): пул мог вернуть attack-путь с ключа на бесключевой узел — фетчер на новом Web3.
    _w3 = get_attack_w3()
    if hasattr(fetcher, "w3") and fetcher.w3 is not _w3:
        fetcher = MorphoPositionsFetcher(_w3, skip_throttle=True)
    ep = attack_endpoint_name()
    try:
        results, unreadable = fetcher.fetch_multi_user_positions_ex(
            list(addr_set), market_borrowers=scoped)
    except Exception as e:
        _stats["failed"] += 1
        _stats["rotations"] += 1
        fetcher = MorphoPositionsFetcher(get_attack_w3(rotate=True), skip_throttle=True)
        _log_failure(ep, e)
        return fetcher
    _stats["ok"] += 1
    _progress.mark("attack_sweep")
    wake: set = set()
    for borrower, recs in results.items():
        try:
            if recs:
                _stats["published"] += 1
                if _feeder._publish(recs[0], borrower):
                    _stats["liq"] += 1
                    wake.add(recs[0]["collateral_symbol"])
            elif borrower in unreadable:
                # P0-1: состояние рынка/позиции не прочитано — это НЕ «позиция
                # закрылась». Воркер, существующий чтобы держать near-liq
                # позиции свежими, сам выкидывал их на RPC-икоте.
                _feeder._stats["evict_held"] += 1
                _stats["held"] += 1
            else:
                _feeder._evict(borrower)
                _stats["evicted"] += 1
        except Exception:
            pass
    for a in wake:
        try:
            _notify_update(a)
        except Exception:
            pass
    return fetcher


def _heartbeat(prev: dict) -> dict:
    d = {k: _stats[k] - prev.get(k, 0) for k in _stats}
    fail_pct = 100.0 * d["failed"] / d["sweeps"] if d["sweeps"] else 0.0
    print(f"[MORPHO_ATTACK] {_STATS_LOG_SEC:.0f}s: sweeps={d['sweeps']} ok={d['ok']} "
          f"failed={d['failed']} ({fail_pct:.0f}%) published={d['published']} liq={d['liq']} "
          f"evicted={d['evicted']} held={d['held']} rot={d['rotations']} | "
          f"ep={attack_endpoint_name()} | total sweeps={_stats['sweeps']} "
          f"failed={_stats['failed']} published={_stats['published']}")
    return dict(_stats)


def morpho_attack_refresh_worker() -> None:
    """High-cadence near-liq refresh on the dedicated keep-alive endpoint (un-throttled)."""
    fetcher = MorphoPositionsFetcher(get_attack_w3(), skip_throttle=True)
    print(f"[MORPHO_ATTACK] started — window HF<{_WINDOW}, cadence {_SWEEP_SEC}s, cap {_CAP} "
          f"(dedicated keep-alive on {attack_endpoint_name()}, isolated from cold ring)")
    prev = dict(_stats)
    last_hb = time.time()
    while not KILL_EVENT.is_set():
        t0 = time.time()
        try:
            fetcher = _sweep(fetcher, t0)
        except Exception as e:
            print(f"[MORPHO_ATTACK] loop error: {e}")
        if t0 - last_hb >= _STATS_LOG_SEC:
            prev = _heartbeat(prev)
            last_hb = t0
        if KILL_EVENT.wait(max(1.0, _SWEEP_SEC - (time.time() - t0))):
            break
