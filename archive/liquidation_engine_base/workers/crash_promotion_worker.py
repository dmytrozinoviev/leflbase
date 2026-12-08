"""
Crash Promotion Worker — FIX-3.1 (аудит пролива 2026-06-05, Фаза 3).

Проблема (категория «(а) позиция в БД, не в watchlist» — 514 ликвидаций, $90k):
на обвале admission scan hf_worker'а кладёт кандидатов в borrowers_queue, которую
hf_batch_worker дренирует по 20 borrowers за aggregate3 под общим cold-slot
(2-3 req/s, конкуренция с deep scan / OBSERVATION revalidation) — позиции с
last_hf 1.3–2.0 доезжают до watchlist через минуты, когда конкурент уже забрал
ликвидацию (кейс 0xea4e84f8: watchlist опоздал на 6 секунд, $15.3k).

Решение: hf_worker на каждом PRICE_UPDATE зовёт record_price(asset, price)
(in-memory, без RPC/DB). Падение ≥ CRASH_DROP_PCT_PER_MIN от пика скользящего
60s-окна → триггер в внутреннюю очередь. Этот воркер по триггеру:
  1. берёт admission-кандидатов этого collateral из БД (та же проекционная
     выборка get_admission_candidates_by_collateral, что у near-scan, но с
     crash-лимитом CRASH_PROMOTION_LIMIT вместо 400);
  2. отфильтровывает уже-watchlisted;
  3. проверяет on-chain HF Multicall3-батчами по 50 (паттерн near_cascade_monitor)
     НАПРЯМУЮ через cold pool — мимо borrowers_queue/hf_batch;
  4. HF < HF_WATCHLIST_THRESHOLD → add_position("PENDING") в watchlist +
     positions_queue (HOT для HF < HF_MAINTAIN_THRESHOLD, иначе WARM).

Существующий near-scan в hf_worker не трогается — он остаётся путём для
до-crash движений (<2%/мин); дедуп против двойной работы обеспечивают
watchlist-фильтр здесь и _wl_with_liq-проверка в hf_batch_worker.
"""

import queue
import threading
import time

import config
import services.worker_health_monitor as _health

from cache.watchlist_cache import add_position, snapshot as _wl_snapshot
from cache.position_cache import Position
from queues.positions_queue import add_addresses, PRIORITY_HOT, PRIORITY_WARM
from services.aave_hf_fetcher import AaveHFFetcher
from services.rpc_cold_pool import (
    get_cold_w3 as _get_cold_w3,
    on_cold_429 as _on_cold_429,
    mark_cold_ok as _mark_cold_ok,
)
from config import HF_WATCHLIST_THRESHOLD, HF_MAINTAIN_THRESHOLD
from core.kill_switch import KILL_EVENT
import db.database as db

_BATCH_SIZE = 50          # Multicall3 sub-calls per cold pool request (как в near_cascade_monitor)
_WINDOW_SEC = 60.0        # скользящее окно «%/мин»
_LOOP_TICK_SEC = 5

# ── Trigger state (пишет hf_worker через record_price, читает воркер) ─────────
_lock = threading.Lock()
_price_window: dict[str, list[tuple[float, float]]] = {}  # asset → [(ts, price), ...] за 60s
_last_promo:   dict[str, float] = {}                      # asset → ts последнего bulk-прохода
_triggers: "queue.Queue[tuple[str, float, float]]" = queue.Queue()  # (asset, price, drop_pct)


def record_price(asset: str, price: float) -> None:
    """Hot-path hook из hf_worker: O(окно) in-memory, без RPC/DB.

    Триггерит crash promotion, когда price упал на ≥ CRASH_DROP_PCT_PER_MIN
    от максимума последних 60 секунд (cooldown CRASH_PROMOTION_COOL_SEC per asset).
    """
    if not getattr(config, "CRASH_PROMOTION_ENABLED", True) or price <= 0:
        return
    now = time.time()
    with _lock:
        win = _price_window.setdefault(asset, [])
        win.append((now, price))
        # prune за пределами окна
        cutoff = now - _WINDOW_SEC
        while win and win[0][0] < cutoff:
            win.pop(0)

        peak = max(p for _, p in win)
        if peak <= 0:
            return
        drop = (peak - price) / peak
        if drop < getattr(config, "CRASH_DROP_PCT_PER_MIN", 0.02):
            return
        cool = getattr(config, "CRASH_PROMOTION_COOL_SEC", 60.0)
        if now - _last_promo.get(asset, 0.0) < cool:
            return
        _last_promo[asset] = now
    _triggers.put((asset, price, drop))


def crash_promotion_worker():

    print(
        f"[CRASH_PROMO] worker started — trigger ≥{getattr(config, 'CRASH_DROP_PCT_PER_MIN', 0.02):.1%}/min, "
        f"cooldown {getattr(config, 'CRASH_PROMOTION_COOL_SEC', 60.0):.0f}s, "
        f"limit {getattr(config, 'CRASH_PROMOTION_LIMIT', 2000)}, batch {_BATCH_SIZE}"
    )

    while not KILL_EVENT.is_set():
        _health.heartbeat("crash_promotion")
        try:
            asset, price, drop = _triggers.get(timeout=_LOOP_TICK_SEC)
        except queue.Empty:
            continue
        try:
            _run_promotion(asset, price, drop)
        except Exception as e:
            print(f"[CRASH_PROMO] {asset} promotion error: {e}")


def _run_promotion(asset: str, price: float, drop: float) -> None:
    t0 = time.time()

    candidates = db.get_admission_candidates_by_collateral(
        asset, price, limit=getattr(config, "CRASH_PROMOTION_LIMIT", 2000),
    )
    if not candidates:
        print(f"[CRASH_PROMO] {asset} −{drop:.1%}/min: no DB admission candidates")
        return

    # Уже-watchlisted покрыты hf_worker'ом (in-memory HF каждый тик) — пропускаем.
    _watched = {b for pos_dict in _wl_snapshot().values() for b in pos_dict}
    to_check = [b for b in candidates if b not in _watched]
    if not to_check:
        print(
            f"[CRASH_PROMO] {asset} −{drop:.1%}/min: all {len(candidates)} candidates already watchlisted"
        )
        return

    print(
        f"[CRASH_PROMO] {asset} −{drop:.1%}/min @ ${price:,.2f}: "
        f"{len(to_check)} DB candidates → direct Multicall3 (bypass hf_batch)"
    )

    w3 = _get_cold_w3()
    hf_fetcher = AaveHFFetcher(w3)

    checked = 0
    n_promoted = 0
    promoted_hot: list[str] = []
    promoted_warm: list[str] = []

    for i in range(0, len(to_check), _BATCH_SIZE):
        if KILL_EVENT.is_set():
            break
        batch = to_check[i:i + _BATCH_SIZE]
        try:
            # fetch_batch сам берёт acquire_cold_slot (глобальный rate cap)
            accounts = hf_fetcher.fetch_batch(batch)
            if accounts:
                _mark_cold_ok()
        except Exception as e:
            if _on_cold_429(e):
                w3 = _get_cold_w3()
                hf_fetcher = AaveHFFetcher(w3)
                print(f"[CRASH_PROMO] provider rotated → {w3.provider.endpoint_uri}")
            else:
                print(f"[CRASH_PROMO] {asset} batch error: {e}")
            time.sleep(1)
            continue

        if not accounts:
            continue
        checked += len(accounts)

        for acc in accounts:
            borrower = acc["address"]
            hf       = acc["hf"]
            debt_usd = acc["debt_usd"]
            coll_usd = acc["collateral_usd"]

            db.upsert_borrower(borrower, hf=hf, debt_usd=debt_usd, coll_usd=coll_usd)

            if hf >= HF_WATCHLIST_THRESHOLD:
                continue

            # Placeholder до position_breakdown_worker — как в hf_batch/near_cascade_monitor
            pos = Position(
                collateral_amount=coll_usd,
                debt_amount=debt_usd,
                liq_price=0.0,
            )
            add_position("PENDING", borrower, pos)
            if hf < HF_MAINTAIN_THRESHOLD:
                promoted_hot.append(borrower)
            else:
                promoted_warm.append(borrower)
            print(
                f"[CRASH_PROMO] {asset} crash-drop: {borrower[:12]}... "
                f"HF={hf:.3f} debt=${debt_usd:.0f} → watchlist"
            )

        # Промоутим по мере готовности батча — не ждём конца всего прохода:
        # первые батчи (last_hf ASC = самые рисковые) уезжают в breakdown сразу.
        if promoted_hot:
            add_addresses(promoted_hot, priority=PRIORITY_HOT)
            n_promoted += len(promoted_hot)
            promoted_hot = []
        if promoted_warm:
            add_addresses(promoted_warm, priority=PRIORITY_WARM)
            n_promoted += len(promoted_warm)
            promoted_warm = []

    print(
        f"[CRASH_PROMO] {asset} done: {checked}/{len(to_check)} on-chain checked, "
        f"{n_promoted} promoted → watchlist in {time.time() - t0:.1f}s"
    )
