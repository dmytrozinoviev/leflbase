"""
Morpho refresh worker (Phase C / S4 / C8, 2026-07-20) — TIERED, ISOLATED feeder.

Mirror of workers/compound_scan_worker.py for the isolated Morpho watchlist. Replaces no flat
scan — it is Morpho's COLD layer, structurally identical to the Compound feeder (HF-proximity
tiers + admission filter + priority admit), differing only where Morpho itself differs (plan §3):

    HOT        (hf < 1.02)         → refresh every MORPHO_REFRESH_HOT_SEC (30 s)
    MAINTAINED (1.02 ≤ hf < 1.10)  → refresh every MORPHO_REFRESH_WARM_SEC (70 s)
    OBSERVATION(1.10 ≤ hf < 1.20)  → refresh every MORPHO_REFRESH_OBS_SEC (1800 s)
    near-liq   (hf < 1.005)        → accelerated (MORPHO_NEAR_REFRESH_SEC, 5 s)
    emergency  (age ≥ 300 s)       → force refresh regardless of tier
    admission  (mapped-but-not-watchlisted) → rotating cheap scan to discover at-risk
    priority   (freshly-discovered) → HF-checked on the NEXT loop (discovery fast-track)

Each refresh updates the isolated morpho_watchlist + morpho_record_cache + morpho_asset_index +
morpho_oracle_cache (fresh liq_price, onchain_hf, oracle_price, presigned calldata) and wakes the
sniper (notify_update) on a freshly-liquidatable position.

Two Morpho specifics (plan §3):
  • Market scoping — the fetcher probes each market only for the borrowers discovery mapped into
    it (discovery.get_market_borrowers()), not every address in every market. The feeder's whole
    candidate universe IS that scoping map, so every probe is correctly market-scoped.
  • Per-market oracle — the record carries the market's own oracle.price() (×1e36); _publish seeds
    morpho_oracle_cache with it so the gate/floor see a fresh per-market sample (plan §3.1).

The live Aave watchlist / borrowers_queue / breakdown AND the Compound feeder are never touched
(full isolation, Invariants #1/#2/#3).
"""

from __future__ import annotations

import heapq
import math
import threading
import time

import config
import db.database as db
from cache import morpho_record_cache as _mrec
from cache import morpho_watchlist as _mwl
from cache import morpho_asset_index as _aidx
from cache import morpho_oracle_cache as _moc
from cache.position_cache import Position, record_onchain_hf as _record_onchain_hf
from cache.price_cache import get_price as _get_price, notify_update as _notify_update
from core.adapters import registry as _adapters
from core.kill_switch import KILL_EVENT
# Variant A: isolated protocol cold pool for Morpho (separate budget from Aave). API-compatible.
from services.rpc_protocol_pool import (
    get_protocol_w3 as get_cold_w3,
    on_protocol_429 as on_cold_429,
    get_slot_stats as _slot_stats,
)
from services.morpho_positions_fetcher import MorphoPositionsFetcher, pos_rpc_stats as _pos_rpc_stats
import services.morpho_discovery as _disc

# ── tier cadences (mirror Aave/Compound) ─────────────────────────────────────────
_REFRESH_HOT_SEC   = float(getattr(config, "MORPHO_REFRESH_HOT_SEC", 30.0))
_REFRESH_WARM_SEC  = float(getattr(config, "MORPHO_REFRESH_WARM_SEC", 70.0))
_REFRESH_OBS_SEC   = float(getattr(config, "MORPHO_REFRESH_OBS_SEC", 1800.0))
_HOT_HF            = 1.02
_MAINTAINED_HF     = 1.10
_NEAR_HF           = float(getattr(config, "MORPHO_NEAR_HF", 1.005))
_NEAR_REFRESH_SEC  = float(getattr(config, "MORPHO_NEAR_REFRESH_SEC", 5.0))
_EMERGENCY_AGE_SEC = float(getattr(config, "MORPHO_EMERGENCY_AGE_SEC", 300.0))
_LOOP_SEC          = float(getattr(config, "MORPHO_REFRESH_LOOP_SEC", 5.0))   # scheduler tick (CUT 18.11: из config)
# Readiness №6: предрасчёт calldata в _publish — только когда on-chain confirm выключен
# (иначе гейт всё равно пересобирает её на подтверждённом состоянии, B2).
_PRECALLDATA_ENABLED = bool(getattr(config, "MORPHO_PRECALLDATA_ENABLED",
                                    not getattr(config, "MORPHO_ONCHAIN_CONFIRM", True)))
# mapped-but-un-watchlisted borrowers scanned per loop (rotating) / max due watchlisted
# borrowers refreshed per loop. B7a: из env (дефолты = прежние 300 / 400) — с упаковкой
# MORPHO_POS_PACK проход стоит единицы запросов, и приём поднимается ступенями.
_ADMISSION_BATCH   = int(getattr(config, "MORPHO_ADMISSION_BATCH", 300))
_REFRESH_CAP       = int(getattr(config, "MORPHO_REFRESH_CAP", 400))
_STATS_LOG_SEC     = 50.0    # periodic [MORPHO_REFRESH] heartbeat

# borrower → collateral_symbol published (for precise eviction)
_published: dict[str, str] = {}
# borrower → last refresh epoch (tier cadence)
_last_refresh: dict[str, float] = {}
_lock = threading.Lock()
# P0-2: admission-очередь по времени последнего скана {borrower → epoch}. Заменила курсор по
# списку из `set` (порядок пересобирался каждый тик → покрытие без гарантий, см. _admission_slice).
_adm_seen: dict[str, float] = {}
_adm_lock = threading.Lock()
# G6 (пролив 2026-09-02): что admission-скан УЖЕ узнал про заёмщика — {borrower: (debt_usd, hf)}.
# Очередь по возрасту (P0-2) гарантирует ПОКРЫТИЕ, но не приоритет: позиция на $3 398 стоит
# в ней наравне с пылью на $5, а полный обход 52 539 адресов при батче 300 занимает ≈49 мин.
# 31 из 44 пропусков второго пролива 02.09 — `mapped_not_watchlisted`, включая $3 398 и $842.
# Эти два числа скан и так читает (`debt_usd`, `health_factor` в записи) и выбрасывает, если
# позиция не прошла порог вотчлиста. Запоминаем — лишних RPC ноль.
_adm_size: dict[str, tuple] = {}
_ADM_SIZE_SHARE = float(getattr(config, "MORPHO_ADMISSION_SIZE_SHARE", 0.30))
_ADM_SIZE_MIN_USD = float(getattr(config, "MORPHO_ADMISSION_SIZE_MIN_USD", 500.0))
_ADM_SIZE_HF_MAX = float(getattr(config, "MORPHO_ADMISSION_SIZE_HF_MAX", 1.6))
_ADM_SIZE_MIN_INTERVAL = float(getattr(config, "MORPHO_ADMISSION_SIZE_MIN_INTERVAL_SEC", 30.0))

# Mixed semantics, deliberately: watchlisted/refreshed/admitted/priority are overwritten
# each loop (per-cycle), evicted/errors accumulate for the process lifetime. started_at
# lets the stats line label the latter as cumulative — see FIX-MORPHO-STAT-SEMANTICS.
_stats = {"watchlisted": 0, "refreshed": 0, "admitted": 0, "evicted": 0,
          "priority": 0, "last_loop": 0.0, "errors": 0, "started_at": time.time(),
          # P0-1: сколько раз эвикшен НЕ состоялся, потому что состояние не прочиталось
          # (кумулятивно). fetch_errors — падения самого fetch (подмножество errors).
          "evict_held": 0, "fetch_errors": 0,
          # P0-2: гарантия покрытия admission — размер очереди, возраст самого старого
          # элемента взятого среза и оценка полного обхода. Печатаются в heartbeat.
          "adm_pending": 0, "adm_never": 0, "adm_lag_sec": -1.0, "adm_cycle_sec": 0.0,
          # G6: сколько слотов среза ушло в приоритетную полосу по размеру долга.
          "adm_by_size": 0,
          # fixplan C4 — фактическая длительность цикла и её разбивка по фазам.
          # Заявленный планировщик — _LOOP_SEC=5s; near-liq тир обещает 5s, HOT 30s.
          # Если loop_sec ≫ _LOOP_SEC, ни одна из этих каденций не соблюдается, и
          # «обещанные» тиры существуют только в комментариях. Печатается в heartbeat.
          "loop_sec": 0.0, "loop_max_sec": 0.0, "t_prio": 0.0, "t_due": 0.0, "t_adm": 0.0,
          "rpc_calls": 0, "rpc_wait_sec": 0.0}
_last_stats_log = 0.0


def _watchlist_tiers() -> tuple:
    """(hot<1.02, maintained 1.02–1.10, observation 1.10+, liquidatable<1.0) from onchain_hf."""
    hot = maint = obs = liq = 0
    for bucket in _mwl.snapshot().values():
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


def _make_fetcher() -> MorphoPositionsFetcher:
    return MorphoPositionsFetcher(get_cold_w3())


# B1 (ревью 27.09 §4.1): ярус по живому HF, а не только по HF записи.
_TIER_BY_LIVE_HF = bool(getattr(config, "MORPHO_TIER_BY_LIVE_HF", False))
_live_price_fn = None


def tier_hf(borrower: str, pos) -> float:
    """HF, по которому позиция встаёт в ярус refresh / выборку attack-воркера.

    Раньше — только `onchain_hf` записи. 15.09 позиция 0x549f8311 с hf_last=1.0429 сидела в
    MAINT, пока cbXRP падал: по живой цене она уже была ликвидируемой (гейт видел hf=0.9978),
    а refresh до неё не доходил >300 с. С флагом берём min(HF записи, живой HF модели) —
    та же модель и та же цена, что у гейта (`morpho_gate._engine_price_fn`), без RPC.
    Живой HF только ОПУСКАЕТ ярус: модель может ошибаться, но цена ошибки — лишний refresh,
    а не пропущенный."""
    hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
    if not _TIER_BY_LIVE_HF:
        return hf
    rec = _mrec.get(borrower)
    if not rec:
        return hf
    global _live_price_fn
    if _live_price_fn is None:
        from workers.morpho_gate import _engine_price_fn   # lazy: гейт тянет broadcast
        _live_price_fn = _engine_price_fn
    try:
        from services.morpho_positions_fetcher import compute_live_hf_morpho
        live = compute_live_hf_morpho(rec, _live_price_fn)
    except Exception:
        return hf
    if live is not None and 0.0 < live and (hf <= 0.0 or live < hf):
        return float(live)
    return hf


def _tier_due(borrower: str, hf: float, now: float) -> bool:
    """Is this watchlisted borrower due for an on-chain refresh given its HF tier?
    Mirrors Aave/Compound: near-liq acceleration at the line, emergency override for stale data."""
    age = now - _last_refresh.get(borrower, 0.0)
    if age >= _EMERGENCY_AGE_SEC:
        return True
    if 0.0 < hf < _NEAR_HF:
        return age >= _NEAR_REFRESH_SEC
    if hf < _HOT_HF:
        return age >= _REFRESH_HOT_SEC
    if hf < _MAINTAINED_HF:
        return age >= _REFRESH_WARM_SEC
    return age >= _REFRESH_OBS_SEC


# F6 (пролив 30/31.08): порог вменяемости HF при публикации в вотчлист.
_MIN_SANE_HF = float(getattr(config, "MORPHO_MIN_SANE_HF", 1e-4))
_insane_seen: set = set()


def _sane_for_watchlist(hf: float, liq_price: float, borrower: str,
                        coll_symbol: str, loan_symbol: str) -> bool:
    """Публиковать ли позицию в вотчлист — F6.

    `liq_price = collateral_price_usd / hf`, и на ПЫЛЕВОМ коллатерале с реальным долгом
    hf вырождается: 1 wei weETH против 1 WETH долга даёт hf≈9e-19, а значит
    liq_price≈2.3e20. Дальше wake-эвристика `price / liq_price` = 0 — позиция вечно
    «ликвидируема» и прокручивает всю gate chain: за ночь 30/31.08 один такой заёмщик
    (0xE34193154701AB8cAa7786FE728168a6970032E0, weETH/WETH) дал 2 370 из 2 412 скипов
    `low_profit_snapshot`, забив телеметрию 62 реально интересных строк.

    Порог по HF, а не по liq_price: hf < 1e-4 означает, что коллатераль стоит меньше
    0.01% долга — прибыли там не может быть ни при какой цене, и это не «дорого сейчас»,
    а структурно неисполнимо. Здоровые и просто глубоко подводные позиции (hf 0.5–1.2)
    порог не трогает."""
    if math.isfinite(hf) and math.isfinite(liq_price) and hf >= _MIN_SANE_HF:
        return True
    if borrower not in _insane_seen:
        _insane_seen.add(borrower)
        print(f"[MORPHO_REFRESH] insane_liq_price → not watchlisted {borrower[:10]}… "
              f"{coll_symbol}/{loan_symbol} hf={hf:.3e} liq_price={liq_price:.3e}")
    _stats["insane_liq_price"] = _stats.get("insane_liq_price", 0) + 1
    return False


def _publish(record: dict, borrower: str) -> bool:
    """Build/update a Morpho Position from a fetcher record into the isolated watchlist +
    record cache + asset index + oracle cache. Returns True if liquidatable (hf<1)."""
    coll_symbol = record["collateral_symbol"]
    loan_symbol = record.get("debt_symbol", "")
    hf = float(record["health_factor"])
    liq_price = float(record["liq_price"])

    # F6: пылевой коллатераль → liq_price ~1e20 → бесконечные прогоны gate chain.
    if not _sane_for_watchlist(hf, liq_price, borrower, coll_symbol, loan_symbol):
        _evict(borrower)
        return False

    pos = Position(
        collateral_amount=float(record.get("collateral_tokens", 0.0) or 0.0),
        debt_amount=float(record.get("debt_usd", 0.0) or 0.0),
        liq_price=liq_price,
        collateral_asset=record["collateral_asset"],
        collateral_symbol=coll_symbol,
        debt_asset=record["debt_asset"],
        debt_symbol=loan_symbol,
        liq_bonus=float(record.get("liq_bonus", 0.05) or 0.05),
        debt_liq_price=0.0,
        protocol="morpho",
    )
    now = time.time()
    pos.liq_price_updated_at = now
    pos.liq_price_breakdown_at = now
    _record_onchain_hf(pos, hf, now)

    # Presign-equivalent: precompute liquidateMorpho calldata so the gate only signs (plan §4/7).
    #
    # Readiness №6 (2026-08-14): считается только когда он кому-то нужен. При включённом
    # MORPHO_ONCHAIN_CONFIRM гейт ВСЕГДА пересобирает calldata на подтверждённом состоянии
    # (B2), а фолбэк на pre_calldata недостижим — confirm_liquidatable отдаёт state везде,
    # где вердикт True. То есть эта работа (скоринг venue-кандидатов + select_best_route +
    # ABI-энкод) делалась для ≤400 позиций КАЖДЫЙ цикл и выбрасывалась. Флаг симметричен
    # confirm'у: выключат confirm — предрасчёт вернётся сам (config.MORPHO_PRECALLDATA_ENABLED).
    # B5b: на v5 гейт pre_calldata не читает (ноги — по живому состоянию пулов).
    if _PRECALLDATA_ENABLED and not config.morpho_v5_active():
        try:
            adapter = _adapters.get_adapter("morpho")
            record["pre_calldata"] = adapter.build_liquidation(record, borrower)
            record["pre_calldata_at"] = now
        except Exception:
            record["pre_calldata"] = None
    else:
        record["pre_calldata"] = None

    _mrec.put(borrower, record)
    _mwl.add_position(coll_symbol, borrower, pos)
    # Per-market oracle freshness (plan §3.1): the fetcher just read this market's oracle.price().
    try:
        _moc.set_oracle_price(record.get("market_id", ""), int(record.get("oracle_price", 0) or 0), now)
    except Exception:
        pass
    # Asset index: this single-collateral position reacts to a tick on its collateral OR its loan.
    # B4-частично (2026-08-28): если у заёмщика несколько at-risk рынков, фетчер вернул
    # ХУДШИЙ, но записал символы ВСЕХ (`sensitive_assets`). Регистрируем весь набор —
    # иначе тик по коллатералю «скрытой» позиции не будит заёмщика вообще, и она живёт
    # до принудительного рефреша (MORPHO_EMERGENCY_AGE_SEC=300s). Бакет пробуждения
    # остаётся коллатералем ХУДШЕЙ позиции: именно она сейчас в вотчлисте.
    _assets = [coll_symbol] + ([loan_symbol] if loan_symbol and loan_symbol != coll_symbol else [])
    for _a in (record.get("sensitive_assets") or []):
        if _a and _a not in _assets:
            _assets.append(_a)
    _aidx.set_borrower(borrower, _assets, coll_symbol)

    with _lock:
        prev = _published.get(borrower)
        if prev and prev != coll_symbol:
            _mwl.remove_position(prev, borrower)
        _published[borrower] = coll_symbol
        _last_refresh[borrower] = now
    return hf < 1.0


def _evict(borrower: str) -> None:
    with _lock:
        coll_symbol = _published.pop(borrower, None)
        _last_refresh.pop(borrower, None)
    if coll_symbol:
        _mwl.remove_position(coll_symbol, borrower)
    else:
        _mwl.remove_borrower_all(borrower)
    _aidx.remove_borrower(borrower)
    _mrec.remove(borrower)


def evict_borrower(borrower: str) -> None:
    """Public eviction (discovery: Repay/Liquidate → borrowShares==0)."""
    _evict(borrower)


def is_watchlisted(borrower: str) -> bool:
    """Был ли заёмщик в вотчлисте на момент вызова (P1-1: строка промаха должна отличать
    «мы его не нашли» от «нашли, вели и всё равно не выстрелили»)."""
    with _lock:
        return borrower in _published


def _prices_warm() -> bool:
    """Cold-start guard (parity with Compound): don't build/publish model-HF records until the
    core collateral price (WETH) is plausibly seeded. A cold get_price(WETH) (~$1 during warm-up)
    collapses a healthy HF to ~0 → false-liquidatable records. The SafetyGateFloor also blocks at
    fire-time; this keeps garbage out of the watchlist/DB in the first place."""
    from core.gates import price_sanity as _sanity
    return _sanity.is_sane("WETH", _get_price("WETH"))


# ── candidate universe = discovery scoping map (market → borrowers) ───────────────
def _scoping_map() -> dict[str, set]:
    """Discovery-owned {market_id → borrowers} — the feeder's whole candidate universe. Every
    address the feeder scans came from here, so every fetcher probe is correctly market-scoped."""
    try:
        return _disc.get_market_borrowers()
    except Exception:
        return {}


def _scan(fetcher, addresses: list) -> tuple:
    """Scan a set of borrowers (scoped to the markets discovery mapped them into); publish
    at-risk, evict recovered. Returns (fetcher, wake_assets).

    P0-1 (2026-08-21): эвикшен fail-closed. Фетчер отдаёт вторым значением множество
    заёмщиков, чьё состояние прочитать НЕ удалось (нечитаемый рынок, молчащий оракул,
    сбойный подвызов position()) — раньше они приходили как `[]` и были неотличимы от
    «позиция закрылась», что выкидывало near-liq позиции из вотчлиста ровно под нагрузкой
    RPC (11 966 эвикшенов за 142ч при 121 реальной ликвидации на всём Base)."""
    wake_assets: set = set()
    if not addresses:
        return fetcher, wake_assets
    addr_set = set(addresses)
    scoped = {mid: (bs & addr_set) for mid, bs in _scoping_map().items()}
    scoped = {mid: bs for mid, bs in scoped.items() if bs}
    if not scoped:
        return fetcher, wake_assets
    try:
        results, unreadable = fetcher.fetch_multi_user_positions_ex(
            list(addr_set), market_borrowers=scoped)
    except Exception as e:
        _stats["errors"] += 1
        _stats["fetch_errors"] += 1
        on_cold_429(e, fetcher.w3)   # G7: штраф тому клиенту, на котором упало
        return _make_fetcher(), wake_assets

    db_rows: list = []          # MRB (18.11): перепись — одной транзакцией после цикла (было: upsert+commit на строку)
    for borrower, recs in results.items():
        if recs:
            try:
                r = recs[0]
                # G6: запоминаем размер и HF ДО решения о публикации — приоритет допуска
                # (см. _admission_slice) строится ровно на этих двух числах, и других
                # источников про не-вотчлистного заёмщика у нас нет.
                try:
                    with _adm_lock:
                        _adm_size[borrower] = (float(r.get("debt_usd", 0.0) or 0.0),
                                               float(r.get("health_factor", 0.0) or 0.0))
                except Exception:
                    pass
                if _publish(r, borrower):
                    wake_assets.add(r["collateral_symbol"])
                try:
                    _hf = float(r["health_factor"])
                    db_rows.append((borrower, _hf, float(r.get("debt_usd", 0.0) or 0.0),
                                    float(r.get("collateral_usd", 0.0) or 0.0), 1 if _hf < 1.0 else 0))
                except Exception:
                    pass
            except Exception:
                _stats["errors"] += 1
        else:
            if borrower in unreadable:
                _stats["evict_held"] += 1      # состояние не прочитано → не эвиктим (P0-1)
                continue
            with _lock:
                was_pub = borrower in _published
            if was_pub:
                _evict(borrower)
                _stats["evicted"] += 1
    _write_census(db_rows)
    return fetcher, wake_assets


def _write_census(db_rows: list) -> None:
    """MRB: HF/долг/залог просканированных — в protocol_borrowers одной пачкой. Пачка упала — построчно,
    как было (одна битая строка не теряет остальные). Ошибки БД не трогают скан (как и раньше — except: pass)."""
    if not db_rows:
        return
    try:
        db.upsert_protocol_borrowers_hf_bulk(db_rows, "morpho")
        return
    except Exception as e:
        _stats["db_bulk_fail"] = _stats.get("db_bulk_fail", 0) + 1
        if _stats["db_bulk_fail"] <= 3:
            print(f"[MORPHO_REFRESH] census bulk failed → per-row: {type(e).__name__}: {str(e)[:160]}")
    for borrower, hf, debt, coll, is_liq in db_rows:
        try:
            db.upsert_protocol_borrower(borrower, "morpho", hf=hf, debt_usd=debt, coll_usd=coll,
                                        is_liquidatable=is_liq)
        except Exception:
            pass


def _due_watchlisted(now: float) -> list:
    """Watchlisted borrowers whose tier cadence is due, HOT-first, capped."""
    snap = _mwl.snapshot()
    due_hot, due_rest = [], []
    seen: set = set()
    for coll, bucket in snap.items():
        for b, pos in bucket.items():
            if b in seen:
                continue
            seen.add(b)
            hf = tier_hf(b, pos) or 2.0
            if hf <= 0:
                hf = 2.0
            if _tier_due(b, hf, now):
                (due_hot if hf < _HOT_HF else due_rest).append(b)
    return (due_hot + due_rest)[:_REFRESH_CAP]


# ── Priority admission (Aave/Compound parity) ────────────────────────────────────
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
    """Next slice of mapped borrowers NOT yet watchlisted (cheap scan to discover at-risk).
    Universe = the discovery scoping map (every borrower there is market-scoped).

    P0-2 (2026-08-21). Раньше здесь был курсор по СПИСКУ ИЗ `set`:

        fresh = [a for a in universe if a not in watch]   # порядок = раскладка хэш-таблицы
        sl = fresh[_adm_cursor % len(fresh) : ...]

    `universe` пересобирался каждый тик из `_market_borrowers`, который дискавери мутирует
    непрерывно, — а порядок итерации `set` в CPython зависит от раскладки таблицы. Замер на
    62k адресов (311 рынков, как на проде): добавление 3 и удаление 3 адресов сдвигает индекс
    у 36.7% элементов. То есть курсор не «шёл по кругу», а каждый тик стартовал по новой
    раскладке — приём вырождался в случайную выборку БЕЗ гарантии покрытия: медиана ~35 мин,
    p99 ≈ 4ч, гарантии нет вообще. Отсюда наблюдаемые разрывы 3ч45м между замерами HF у
    позиции с HF=1.002 (каскад cbXRP 15.08).

    Теперь — очередь по времени последнего admission-скана: берём самых давно не читанных
    (никогда не читанные идут первыми). Каждый адрес, попавший в срез, штампуется, поэтому
    вернуться раньше остальных он не может → полный обход universe гарантирован за
    ceil(len(fresh)/_ADMISSION_BATCH) тиков. Фактический возраст самого старого элемента среза
    печатается в heartbeat (`adm_lag`) — это и есть измеренная гарантия покрытия."""
    universe: set = set()
    for bs in _scoping_map().values():
        universe.update(bs)
    if not universe:
        return []
    with _lock:
        watch = set(_published)
    fresh = [a for a in universe if a not in watch]
    if not fresh:
        _stats["adm_pending"] = 0
        return []

    with _adm_lock:
        # ── G6: полоса ПРИОРИТЕТА по размеру ────────────────────────────────────────
        # Забирает _ADM_SIZE_SHARE батча под заёмщиков, про которых прошлый скан уже
        # знает: долг ≥ _ADM_SIZE_MIN_USD и HF в пределах _ADM_SIZE_HF_MAX. Для них
        # каденция становится ~_ADM_SIZE_MIN_INTERVAL вместо полного обхода (≈49 мин
        # на замере 02.09). Никогда не сканированные сюда НЕ попадают — про них размер
        # неизвестен, и они идут строго через полосу возраста ниже.
        n_size = int(_ADMISSION_BATCH * max(0.0, min(0.9, _ADM_SIZE_SHARE)))
        big: list = []
        if n_size > 0:
            _cands = [
                a for a in fresh
                if (_adm_size.get(a, (0.0, 0.0))[0] >= _ADM_SIZE_MIN_USD
                    and 0.0 < _adm_size.get(a, (0.0, 0.0))[1] <= _ADM_SIZE_HF_MAX
                    and (now - _adm_seen.get(a, 0.0)) >= _ADM_SIZE_MIN_INTERVAL)
            ]
            big = heapq.nlargest(n_size, _cands,
                                 key=lambda a: (_adm_size[a][0], a))
        big_set = set(big)

        # ── Полоса ПОКРЫТИЯ по возрасту (P0-2, неизменна) ──────────────────────────
        # Самые давно (или никогда) не сканированные — вперёд. Ключ (last_seen, addr):
        # адрес во втором элементе делает порядок полностью детерминированным при равных
        # таймстампах (в т.ч. на холодном старте, где все они 0.0). Гарантия полного
        # обхода сохраняется: приоритетная полоса берёт СВОИ слоты, не чужие, и её
        # участники всё равно штампуются `_mark_admission_scanned`.
        sl_age = heapq.nsmallest(_ADMISSION_BATCH - len(big),
                                 [a for a in fresh if a not in big_set],
                                 key=lambda a: (_adm_seen.get(a, 0.0), a))
        sl = big + sl_age
        oldest = _adm_seen.get(sl_age[0], 0.0) if sl_age else now
        never = sum(1 for a in sl if a not in _adm_seen)
        _stats["adm_by_size"] = len(big)
        _prune_adm_seen(universe)

    _stats["adm_pending"] = len(fresh)
    _stats["adm_never"] = never
    # Возраст самого старого элемента среза; 0.0 = его ещё ни разу не сканировали.
    _stats["adm_lag_sec"] = (now - oldest) if oldest > 0 else -1.0
    # Оценка полного обхода при текущем размере очереди и фактической длительности цикла.
    # G6: считаем по слотам ПОЛОСЫ ПОКРЫТИЯ, а не по всему батчу — приоритетная полоса
    # ходит по своим адресам повторно и обход очереди не двигает. Иначе `adm_cycle` в
    # heartbeat врал бы ровно на долю приоритета.
    _cov_slots = max(1, _ADMISSION_BATCH - _stats.get("adm_by_size", 0))
    _stats["adm_cycle_sec"] = (len(fresh) / _cov_slots) * max(
        _LOOP_SEC, float(_stats.get("loop_sec", 0.0) or 0.0))
    return sl


def _mark_admission_scanned(addresses: list, ts: float) -> None:
    """Проштамповать успешно просканированный срез (P0-2). Вызывается ТОЛЬКО когда фетч не
    упал: иначе упавший срез ушёл бы в конец очереди непрочитанным."""
    if not addresses:
        return
    with _adm_lock:
        for a in addresses:
            _adm_seen[a] = ts


def _prune_adm_seen(universe: set) -> None:
    """Выкинуть из очереди адреса, которых больше нет в scoping map (иначе словарь растёт
    вместе с историей дискавери и течёт в gen2). Вызывается под _adm_lock."""
    if len(_adm_seen) <= 2 * max(1, len(universe)):
        return
    for a in [a for a in _adm_seen if a not in universe]:
        _adm_seen.pop(a, None)
        _adm_size.pop(a, None)      # G6: хинт размера живёт ровно столько же


# ── WS (15.10): тёплый старт watchlist — services/warm_start.py ──────────────────────────────
_WATCH_SNAP = "morpho_watch_seed.json.gz"
_watch_last_save = [0.0]
_seed_queue: list = []                       # заёмщики снимка, по возрастанию HF
_seed_stats = {"loaded": 0, "scanned": 0, "t0": 0.0, "done": False}


def _save_watch_snapshot(now: float) -> int:
    if now - _watch_last_save[0] < float(getattr(config, "MORPHO_WARM_START_WATCH_SAVE_SEC", 60.0)):
        return 0
    _watch_last_save[0] = now
    seen: dict = {}
    for bucket in _mwl.snapshot().values():
        for b, pos in bucket.items():
            if b in seen:
                continue
            try:
                seen[b] = round(float(tier_hf(b, pos) or 2.0), 5)
            except Exception:
                seen[b] = 2.0
    if not seen:
        return 0
    try:
        from services import warm_start as _ws
        _ws.save(_WATCH_SNAP, seen)
    except Exception as e:
        print(f"[MORPHO_WARM_START] watch save failed: {type(e).__name__}: {e}")
        return 0
    return len(seen)


def _load_watch_seed() -> int:
    if not getattr(config, "MORPHO_WARM_START", True):
        return 0
    from services import warm_start as _ws
    data, age = _ws.load(_WATCH_SNAP, float(getattr(config, "MORPHO_WARM_START_WATCH_MAX_AGE_H", 6.0)) * 3600)
    if not data:
        print(f"[MORPHO_WARM_START] watch: снимка нет/старый (age={age}) — приём по обычной очереди")
        return 0
    _seed_queue[:] = [b for b, _hf in sorted(data.items(), key=lambda x: (x[1] if x[1] > 0 else 2.0, x[0]))]
    _seed_stats.update(loaded=len(_seed_queue), scanned=0, t0=time.time(), done=False)
    print(f"[MORPHO_WARM_START] watch: {len(_seed_queue)} заёмщиков снимка ({age / 60:.0f} мин) — "
          f"скан из цепи по возрастанию HF, {int(getattr(config, 'MORPHO_WARM_START_BATCH', 1000))}/цикл")
    return len(_seed_queue)


def _seed_slice() -> list:
    """Следующая порция полосы тёплого старта — после подъёма карты дискавери (или 60 с)."""
    if not _seed_queue:
        return []
    # WS2 (09.11): ждать карту scoping до MORPHO_WARM_START_WAIT_SEC (было 60 с). 07:40 карта грузилась 112 с —
    # скан снимка ушёл при пустой карте, 10580/10580 «просканировано» → watchlist=0, добор по 300/цикл ≈30 мин.
    if not _disc.preload_done.is_set() and time.time() - _seed_stats["t0"] < float(
            getattr(config, "MORPHO_WARM_START_WAIT_SEC", 300.0)):
        return []
    n = int(getattr(config, "MORPHO_WARM_START_BATCH", 1000))
    out = _seed_queue[:n]
    del _seed_queue[:n]
    return out


def morpho_refresh_worker() -> None:
    """Tiered refresh + admission scheduler (background daemon)."""
    print(f"[MORPHO_REFRESH] started (HOT={_REFRESH_HOT_SEC}s/MAINT={_REFRESH_WARM_SEC}s/"
          f"OBS={_REFRESH_OBS_SEC}s, admission={_ADMISSION_BATCH}/loop)")
    fetcher = _make_fetcher()
    try:
        _load_watch_seed()                    # WS: порядок скана после рестарта
    except Exception as e:
        print(f"[MORPHO_WARM_START] watch load failed: {type(e).__name__}: {e}")
    while not KILL_EVENT.is_set():
        t0 = time.time()
        try:
            # Cold-start guard: skip scanning until WETH price is plausibly seeded — avoids
            # publishing false-liquidatable records during the post-restart price warm-up.
            if not _prices_warm():
                if KILL_EVENT.wait(_LOOP_SEC):
                    break
                continue

            # Priority HF-check of freshly-discovered borrowers FIRST (parity) — onboards a new
            # at-risk borrower in ~1 loop (seconds) vs a full admission rotation.
            _t = time.time()
            prio = _drain_priority(_REFRESH_CAP)
            fetcher, wake0 = _scan(fetcher, prio)
            _stats["priority"] = len(prio)
            _stats["t_prio"] = time.time() - _t

            # WS: полоса тёплого старта — адреса прошлого watchlist, из цепи, по возрастанию HF
            seed = _seed_slice()
            if seed:
                # WS2: адреса, которых карта ещё не знает (рынок не поднялся) — назад в очередь (≤3 попыток), не в никуда
                _smap = _scoping_map()
                _known = set().union(*_smap.values()) if _smap else set()
                _miss = [b for b in seed if b not in _known]
                if _miss and _seed_stats.get("requeue", 0) < 3 * max(1, int(_seed_stats.get("loaded", 0) or 0)):
                    _seed_stats["requeue"] = _seed_stats.get("requeue", 0) + len(_miss)
                    _seed_queue.extend(_miss)
                    _seed_stats["loaded"] = int(_seed_stats.get("loaded", 0) or 0)
                    seed = [b for b in seed if b in _known]
                    _seed_stats["scanned"] -= len(_miss)
                fetcher, wake_s = _scan(fetcher, seed)
                wake0 = wake0 | wake_s
                _seed_stats["scanned"] += len(seed)
                if not _seed_queue and not _seed_stats["done"]:
                    _seed_stats["done"] = True
                    print(f"[MORPHO_WARM_START] watch: {_seed_stats['scanned']}/{_seed_stats['loaded']} "
                          f"просканировано за {time.time() - _seed_stats['t0']:.0f}s — watchlist={_mwl.count()}")

            _t = time.time()
            due = _due_watchlisted(t0)
            fetcher, wake1 = _scan(fetcher, due)
            _stats["refreshed"] = len(due)
            _stats["t_due"] = time.time() - _t

            _t = time.time()
            adm = _admission_slice(t0)
            _fe0 = _stats["fetch_errors"]
            fetcher, wake2 = _scan(fetcher, adm)
            # P0-2: штампуем срез только если фетч не упал — иначе непрочитанные адреса
            # уехали бы в конец очереди и ждали бы полного обхода ни за что.
            if _stats["fetch_errors"] == _fe0:
                _mark_admission_scanned(adm, time.time())
            _stats["admitted"] = len(adm)
            _stats["t_adm"] = time.time() - _t

            for a in (wake0 | wake1 | wake2):
                try:
                    _notify_update(a)
                except Exception:
                    pass

            _stats["watchlisted"] = _mwl.count()
            _stats["last_loop"] = time.time()
            if _seed_stats["done"] or not _seed_stats["loaded"]:
                _save_watch_snapshot(_stats["last_loop"])     # WS: не затирать снимок недособранной книгой
            _stats["loop_sec"] = _stats["last_loop"] - t0
            _stats["loop_max_sec"] = max(_stats["loop_max_sec"], _stats["loop_sec"])

            global _last_stats_log
            if time.time() - _last_stats_log >= _STATS_LOG_SEC:
                _last_stats_log = time.time()
                _slots = _slot_stats(reset=True)
                _stats["rpc_calls"] = _slots["calls"]
                _stats["rpc_wait_sec"] = _slots["wait_sec"]
                _pos = _pos_rpc_stats(reset=True)
                hot, maint, obs, liq = _watchlist_tiers()
                try:
                    # MRB: одним COUNT (было len(get_protocol_borrowers) — 75k строк DictRow раз в 50 с)
                    census = db.count_active_protocol_borrowers("morpho")
                except Exception:
                    census = -1
                # FIX-MORPHO-STAT-SEMANTICS (2026-08-02): watchlisted/refreshed/admitted/
                # priority are ASSIGNED each loop (per-cycle), while evicted/errors are
                # `+= 1` accumulators never reset since process start. Printing both bare
                # in one line reads as if every counter were per-cycle: a steady
                # "errors=13" on a 5-day-old process was misdiagnosed during the 08-01
                # audit as "every Morpho record failing each cycle", when it was 13 errors
                # TOTAL. The totals are still worth logging — just label them.
                _uptime_h = (time.time() - _stats.get("started_at", time.time())) / 3600.0
                print(f"[MORPHO_REFRESH] watchlist={_stats['watchlisted']} "
                      f"hot={hot} maint={maint} obs={obs} liquidatable={liq} | "
                      f"records={_mrec.count()} census={census} | "
                      f"refreshed={_stats['refreshed']} admitted={_stats['admitted']} "
                      f"priority={_stats['priority']} | "
                      # fixplan C4: цикл заявлен на _LOOP_SEC=5s. Если loop здесь
                      # заметно больше, тиры near-liq(5s)/HOT(30s) не выполняются;
                      # rpc_wait показывает, какая часть цикла — наш собственный
                      # троттл (PROTOCOL_POOL_RPS), а не latency провайдера.
                      f"loop={_stats['loop_sec']:.1f}s "
                      f"(max {_stats['loop_max_sec']:.1f}s; prio {_stats['t_prio']:.1f} / "
                      f"due {_stats['t_due']:.1f} / adm {_stats['t_adm']:.1f}) | "
                      f"rpc={_stats['rpc_calls']} in {_STATS_LOG_SEC:.0f}s, "
                      f"throttle_wait={_stats['rpc_wait_sec']:.1f}s "
                      # B7a: позиционные aggregate3 пула и подвызовов в них — «позиций на
                      # запрос» печатается и без упаковки (правило 7: метрика в обоих состояниях).
                      f"pos_rpc={_pos['calls']}×{_pos['subcalls'] / max(1, _pos['calls']):.0f} "
                      f"(pack={'on/' + str(getattr(config, 'MORPHO_POS_PACK_CALLS', 400)) if getattr(config, 'MORPHO_POS_PACK', False) else 'off'}) | "
                      # P0-2: гарантия покрытия admission. adm_lag — возраст самого старого
                      # элемента последнего среза (сколько он ждал скана), adm_cycle —
                      # оценка полного обхода очереди при текущем темпе. Именно эти два
                      # числа отвечают на «как часто проверяется ЛЮБОЙ заёмщик».
                      f"adm_queue={_stats['adm_pending']} "
                      f"(never={_stats['adm_never']}, lag={_stats['adm_lag_sec']:.0f}s, "
                      f"cycle≈{_stats['adm_cycle_sec'] / 60.0:.1f}m, "
                      f"by_size={_stats['adm_by_size']}) | "
                      # Приёмка фиксов 30/31.08: confirm_src показывает, реально ли вердикт
                      # выносится на preconf-состоянии (F1), armed — сколько кандидатов
                      # ушло в очередь вместо мусора и сколько из неё выстрелило (F2),
                      # insane — сколько вырожденных liq_price отсечено на входе (F6).
                      f"confirm_src={_confirm_src_summary()} "
                      f"armed={_armed_summary()} | "
                      # Приёмка фиксов пролива 02.09: preconf_ep — кто из трёх
                      # источников реально держит фид (G1), cb — сколько раз preconf
                      # выключался из цепочки confirm (G2), fee_clamp — сколько раз
                      # ставку пришлось урезать под баланс оператора (G5; ненулевое
                      # значение = кошельки недофинансированы, а не «всё хорошо»).
                      f"preconf_ep={_preconf_ep_summary()} "
                      f"cb={_confirm_breaker_summary()} "
                      # BR15c: выделенный узел confirm — запросов за сутки UTC / потолок.
                      f"resv={_reserved_summary()} "
                      f"fee_clamp={_fee_clamp_summary()} "
                      # G7: `foreign` — сколько ошибок ЧУЖИХ клиентов пришло в пул
                      # (до фикса каждая остужала невиновного провайдера);
                      # `offenders` — кто на самом деле отдаёт 429.
                      f"pool={_pool_health_summary()} "
                      # 2026-09-03: кто держит WSS-стримы. `limit>0` = упирались в
                      # лимит провайдера (Alchemy 429 на рукопожатии), а не в сеть.
                      f"ws={_ws_pool_summary()} | "
                      f"cumulative({_uptime_h:.1f}h): evicted={_stats['evicted']} "
                      f"evict_held={_stats['evict_held']} "
                      f"insane_liq_price={_stats.get('insane_liq_price', 0)} "
                      f"errors={_stats['errors']}")
                # R7: здоровье ВСЕХ HTTP-пулов одной строкой (не только протокольного) —
                # ВНУТРИ heartbeat-ветки (раз в _STATS_LOG_SEC). Первый деплой 27.09 стоял
                # отступом ниже и печатал на каждом проходе цикла: 108 строк за 10 мин.
                try:
                    from services.rpc_health import maybe_summary as _rpc_summary
                    _line = _rpc_summary()
                    if _line:
                        print(_line)
                except Exception:
                    pass
        except Exception as e:
            _stats["errors"] += 1
            print(f"[MORPHO_REFRESH] loop error: {e}")
        if KILL_EVENT.wait(max(0.5, _LOOP_SEC - (time.time() - t0))):
            break


def _confirm_src_summary() -> str:
    """F1: кто именно вынес вердикты confirm'а. `preconf@pending=0` при живом рынке =
    preconf-эндпоинт молча отвалился, и вся фора снова недостижима."""
    try:
        from workers.morpho_gate import get_confirm_source_stats
        st = get_confirm_source_stats()
        return ",".join(f"{k}={v}" for k, v in sorted(st.items())) or "none"
    except Exception:
        return "n/a"


def _preconf_ep_summary() -> str:
    """G1: ok/err по каждому источнику preconf. `mainnet-preconf=0/103` при живых
    соседях — ровно та картина 02.09, когда единственный узел ослеп в секунду блока."""
    try:
        from services.flashblocks_feed import get_endpoint_stats
        st = get_endpoint_stats()
        if not st:
            return "none"
        def _name(u: str) -> str:
            # R2: Chainstack и blastapi оба `base-mainnet.…` — по первой метке хоста они
            # слипались. *.base.org оставляем первой меткой (mainnet-preconf) — ряд
            # телеметрии с 02.09 не рвём.
            parts = u.split("//")[-1].split("/")[0].split(".")
            return parts[0] if u.split("//")[-1].split("/")[0].endswith("base.org") \
                else (parts[-2] if len(parts) >= 2 else parts[0])
        return ",".join(
            f"{_name(u)}={v['ok']}/{v['err']}"
            + ("!" if v.get("cooldown_left") else "")
            for u, v in sorted(st.items()))
    except Exception:
        return "n/a"


def _reserved_summary() -> str:
    """BR15c: `name:req_today/cap` выделенного узла confirm (`!` — потолок исчерпан); `-` — не задан."""
    try:
        from workers.morpho_gate import get_reserved_stats
        st = get_reserved_stats()
        if not st["names"]:
            return "-"
        return f"{'+'.join(st['names'])}:{st['req_today']}/{st['cap'] or '∞'}{'!' if st['capped'] else ''}"
    except Exception:
        return "n/a"


def _confirm_breaker_summary() -> str:
    """G2: сколько раз preconf-звено confirm'а выключалось (и открыто ли сейчас)."""
    try:
        from workers.morpho_gate import get_confirm_breaker_stats
        st = get_confirm_breaker_stats()
        return f"{st['trips']}{'(OPEN)' if st['open'] else ''}"
    except Exception:
        return "n/a"


def _fee_clamp_summary() -> str:
    """G5: сколько файров подписались по УРЕЗАННОЙ под баланс ставке."""
    try:
        from cache.gas_cache import get_clamp_stats
        st = get_clamp_stats()
        if not st.get("count"):
            return "0"
        return f"{st['count']}(last {st['last_from_gwei']}→{st['last_to_gwei']}gwei)"
    except Exception:
        return "n/a"


def _pool_health_summary() -> str:
    """G7: здоровье протокольного RPC-пула. `foreign>0` = кто-то до сих пор сообщает
    пулу о чужих ошибках; `all_cooled>0` = пул стирался целиком и скан спал."""
    try:
        from services.rpc_protocol_pool import get_pool_health, top_offenders
        h = get_pool_health()
        off = ",".join(f"{n}:{e}/{r}" for n, e, r in top_offenders(3)) or "-"
        return (f"cooled={h['cooled']}/{h['providers']},rot={h['rotations']},"
                f"foreign={h['foreign_errors']},unattr={h['unattributed_errors']},"
                f"allcooled={h['all_cooled']}({h['all_cooled_wait_sec']:.0f}s),off[{off}]")
    except Exception:
        return "n/a"


def _ws_pool_summary() -> str:
    """Кто реально держит WSS-подписки (price_feed_loop + morpho_ws на общем пуле).
    `limit>0` = отказ по лимиту провайдера; `!` = эндпоинт сейчас в кулдауне."""
    try:
        import services.ws_endpoint_pool as _wsp
        st = _wsp.get_stats()
        if not st:
            return "none"
        return ",".join(
            f"{_wsp.label(u)}={v['ok']}/{v['fail']}"
            + (f"L{v['limit']}" if v.get("limit") else "")
            + ("!" if v.get("cooldown_left") else "")
            for u, v in sorted(st.items()))
    except Exception:
        return "n/a"


def _armed_summary() -> str:
    """F2: armed/rechecks/fired/expired armed-очереди."""
    try:
        from workers import morpho_armed as _aq
        st = _aq.stats()
        return (f"{st['pending']}(armed={st['armed']},recheck={st['rechecks']},"
                f"fired={st['fired']},exp={st['expired']})")
    except Exception:
        return "n/a"


def get_stats() -> dict:
    return dict(_stats)
