"""
Liquidation Call Monitor — Stage 14 (Aave State Transition Engine).

Detects on-chain LiquidationCall events from aave_state_worker and checks
whether our bot detected and attempted each liquidation.

If a liquidation occurred for a borrower we were monitoring (in watchlist):
  → logs to missed_liquidations DB as competitor-won event
  → provides post-mortem data for replay_engine analysis

If a liquidation occurred for a borrower we were NOT monitoring:
  → logs as discovery gap (we missed the position entirely)

The LiquidationCall event structure (Aave v3):
  LiquidationCall(
    address collateralAsset,  [topic 1 — indexed]
    address debtAsset,        [topic 2 — indexed]
    address user,             [topic 3 — indexed]
    uint256 debtToCover,      [data]
    uint256 liquidatedCollateralAmount,  [data]
    address liquidator,       [data]
    bool receiveAToken        [data]
  )

Note: 'liquidator' is in the non-indexed data field — not decoded here without
full ABI decoding. aave_state_listener extracts borrower (topic[3]) only.
"""

import time
import queue as _q
from collections import OrderedDict
from datetime import datetime

import config
import db.database as db
from cache.watchlist_cache import watchlist_by_asset, snapshot
from config import AAVE_POOL_ADDRESS, COLLATERAL_WHITELIST, DEBT_TOKENS, MIN_PROFIT_USD, MIN_PGR
from core.kill_switch import KILL_EVENT
import services.worker_health_monitor as _health


# In-memory dedup of recently processed tx_hashes within session.
# DB uniqueness is enforced separately via borrower+liq_block combination.
# (legacy — used by the back-compat synchronous process_liquidation_call below)
# P2 #30 (2026-05-30): OrderedDict (insertion-ordered) so overflow eviction drops the
# OLDEST keys via popitem(last=False). The previous `set` + `list(set)[:N]` evicted in
# arbitrary hash order — it could discard a just-added key, letting the same competitor
# LiquidationCall pass dedup again and get re-processed (re-queue/re-analytics) during a cascade.
_seen_tx_hashes: "OrderedDict[str, None]" = OrderedDict()
_MAX_SEEN = 10_000

# WARM P1 #15: hot-path split. process_liquidation_call_fast does ONLY dedup +
# requeue/cooldown of OUR positions (0 RPC, 0 cold-slot) inline in aave_state_worker;
# competitor analytics (cold-RPC gas fetch + profit-estimate + missed_liquidation DB)
# is handed to liquidation_analytics_worker via this bounded queue so a cascade of
# LiquidationCall events can't serialize ≥333ms cold-slot waits in the hot thread.
# §3: dedup on (tx_hash, borrower) — a single competitor tx can liquidate MANY borrowers
# (liquidateMany); keying on tx_hash alone would collapse them and drop our requeues.
_seen_keys: "OrderedDict[tuple, None]" = OrderedDict()   # P2 #30: FIFO eviction (see _seen_tx_hashes)
_analytics_queue: "_q.Queue" = _q.Queue(maxsize=2000)
_analytics_dropped = 0  # count of evts dropped when the analytics queue is full (observability)

# FIX-SENTINEL-PROFIT (2026-07-26): profit_simulator возвращает -999_999.0 как флаг
# «исполнить нельзя» (swap OOG у LUSD>$500, pool_too_shallow). Всё, что ниже этого
# порога, — сентинел, а не деньги: в аналитику идёт NULL. См. _compute_profit_estimate.
_PROFIT_SENTINEL_MAX = -999_000.0


def is_atlas_capture(competitor: str | None,
                     tx_to: str | None = None,
                     tx_input=None) -> bool:
    """FIX-ATLAS-MISS (2026-07-26): захват через Chainlink SVR (Atlas/FastLane)?

    Atlas разлочивает SVR-раунд (`SecondaryRoundIdUpdated`) и вызывает
    `liquidationCall` в ОДНОЙ транзакции — до неё applied-цена оракула позицию не
    ликвидирует, окна для нас не существует физически. Это рекаптур протокола
    (солверу ~3% бонуса), а не упущенная нами прибыль → из miss-метрик исключаем.

    Два независимых признака (см. .claude/ATLAS.md):
      • ликвидатор ∈ ATLAS_LIQUIDATORS (solver-контракт, vanity-боты);
      • инфра-подпись tx: `to` == Atlas EntryPoint либо селектор `metacall`
        (ловит новых солверов, чьих адресов мы ещё не знаем).

    Эталон: tx 0x0d659591… блок 487967404 (ARB/LINK 0x027DD3b7, 2026-07-26).

    G4 (пролив 2026-09-02): сравнение шло с ОДНИМ адресом — арбитрумовским, —
    поэтому на Base функция не срабатывала никогда. Теперь множество
    `config.ATLAS_ENTRYPOINTS` (Arbitrum + Base `0x583dcfef…`, плюс env).
    """
    if competitor and str(competitor).lower() in config.ATLAS_LIQUIDATORS:
        return True
    _eps = getattr(config, "ATLAS_ENTRYPOINTS", None) or {config.ATLAS_ENTRYPOINT}
    if tx_to and str(tx_to).lower() in _eps:
        return True
    if tx_input:
        inp = tx_input if isinstance(tx_input, str) else tx_input.hex()
        if not inp.startswith("0x"):
            inp = "0x" + inp
        if inp[:10].lower() == config.ATLAS_METACALL_SELECTOR:
            return True
    return False


def _compute_profit_estimate(debt_usd: float, liq_bonus: float,
                              collateral_symbol: str, debt_symbol: str) -> tuple:
    """
    Call profit_simulator for a missed liquidation to assess if it was dust.
    Returns (estimated_profit_usd, would_be_filtered, filter_reason).
    All failures return (None, None, None) — best-effort, non-critical.
    """
    if not debt_usd or debt_usd <= 0 or not collateral_symbol or not debt_symbol:
        return None, None, None
    try:
        from analysis.profit_simulator import simulate_profit
        sim = simulate_profit({
            "debt_balance_usd":  debt_usd,
            "liq_bonus":         liq_bonus,
            "collateral_symbol": collateral_symbol,
            "debt_symbol":       debt_symbol,
        })
        profit = sim.get("expected_profit_usd", 0.0)
        pgr    = sim.get("pgr", 0.0)
        # FIX-SENTINEL-PROFIT (2026-07-26): -999_999 у simulate_profit — это УПРАВЛЯЮЩИЙ
        # сентинел «исполнить нельзя» (swap OOG / мелкий пул), а не сумма в долларах. В
        # gates он load-bearing (Gate 5 блокирует такую позицию), но в аналитику его
        # писать нельзя: 142 строки × -$999 999 давали SUM = -$142M по всей истории
        # (-$23M за 30 дней) и ярлык `profit_too_low` вместо реальной причины.
        # Пишем NULL (профит действительно неизвестен) + точную причину.
        if profit <= _PROFIT_SENTINEL_MAX or sim.get("pool_too_shallow"):
            return None, True, (
                "swap_oog_skip" if sim.get("swap_venue") == "oog_skip" else "pool_too_shallow"
            )
        if profit < MIN_PROFIT_USD:
            return profit, True, "profit_too_low"
        if pgr < MIN_PGR:
            return profit, True, "pgr_too_low"
        return profit, False, None
    except Exception:
        return None, None, None


def _process_liquidation_analytics(evt: dict) -> None:
    """
    WARM P1 #15: heavy competitor-analytics for one LiquidationCall — runs in the
    low-priority liquidation_analytics_worker thread, NOT in the hot aave_state_worker
    path. Does the cold-RPC competitor-gas fetch, profit estimate, and missed_liquidation
    DB write + log. Dedup and our-position requeue/cooldown are handled upstream by
    process_liquidation_call_fast (so they are NOT repeated here).

    Args:
        evt: {
            "event_type":     "LiquidationCall",
            "borrower":       str (liquidated user address),
            "collateral_asset": str | None,
            "debt_asset":     str | None,
            "block_number":   int,
            "tx_hash":        str,
        }
    """
    borrower     = evt.get("borrower")
    tx_hash      = evt.get("tx_hash", "")
    block_number = evt.get("block_number", 0)

    if not borrower:
        return

    # Was borrower in our watchlist?
    in_watchlist      = False
    pos               = None
    collateral_symbol = ""
    debt_symbol       = ""

    # FIX-MISS-LEG (2026-06-15, borrower 0xd4b0…): attribute the miss to the leg the
    # competitor ACTUALLY liquidated (event ground truth), not whatever watchlist bucket
    # the borrower is found in first. For a multi-collateral borrower the post-liquidation
    # breakdown may have already flipped the "best collateral" bucket to a different
    # (healthy) leg — recording weETH/WETH (HF>1, correlated) when the real liquidated leg
    # was WETH/WETH (same-asset, sweeper-only) hides the true cause and produces a
    # misleading "blind watchlist_missed". Prefer the bucket matching the on-chain
    # collateralAsset; fall back to the old first-match scan.
    _wl_snap = snapshot()

    def _sym_of(_addr):
        if not _addr:
            return ""
        _info = COLLATERAL_WHITELIST.get(_addr) or DEBT_TOKENS.get(_addr)
        return _info["symbol"] if _info else ""

    _evt_coll_sym = _sym_of(evt.get("collateral_asset"))
    _evt_debt_sym = _sym_of(evt.get("debt_asset"))

    if _evt_coll_sym and borrower in _wl_snap.get(_evt_coll_sym, {}):
        in_watchlist      = True
        pos               = _wl_snap[_evt_coll_sym][borrower]
        collateral_symbol = _evt_coll_sym
        debt_symbol       = (pos.debt_symbol if pos else "") or _evt_debt_sym
    else:
        for asset_sym, positions in _wl_snap.items():
            if borrower in positions:
                in_watchlist      = True
                pos               = positions[borrower]
                collateral_symbol = asset_sym
                debt_symbol       = pos.debt_symbol if pos else ""
                break

    # Skip if our bot recently attempted this borrower (success or revert).
    # Uses timestamp-based check: executions within last 60 seconds.
    if db.bot_executed_liquidation_recently(borrower):
        return

    # Log as missed liquidation using the existing schema
    debt_usd  = pos.debt_amount if pos else 0.0
    liq_price = pos.liq_price   if pos else 0.0
    liq_bonus = pos.liq_bonus   if pos else 0.05

    # ── reason_not_in_db (populated for not_discovered only) ─────────────────
    reason_not_in_db = None

    if not in_watchlist:
        _coll_addr = evt.get("collateral_asset")
        _debt_addr = evt.get("debt_asset")

        # Decode symbol/bonus from known token lists
        if _coll_addr:
            _coll_info = COLLATERAL_WHITELIST.get(_coll_addr) or DEBT_TOKENS.get(_coll_addr)
            if _coll_info:
                collateral_symbol = _coll_info["symbol"]
                if "liq_bonus" in _coll_info:
                    liq_bonus = _coll_info["liq_bonus"]
            elif _coll_addr:
                collateral_symbol = _coll_addr[:10]
        if _debt_addr:
            _debt_info = DEBT_TOKENS.get(_debt_addr) or COLLATERAL_WHITELIST.get(_debt_addr)
            if _debt_info:
                debt_symbol = _debt_info["symbol"]
            elif _debt_addr:
                debt_symbol = _debt_addr[:10]

        # Decode debt_usd from event's debtToCover (available even after liquidation).
        # debtToCover is in debt token units — use token price to convert to USD.
        # This is ~50% of total debt (CLOSE_FACTOR), store as liquidation size.
        _debt_to_cover_raw = evt.get("debt_to_cover_raw", 0)
        if _debt_to_cover_raw and _debt_addr:
            try:
                _d_info = DEBT_TOKENS.get(_debt_addr) or COLLATERAL_WHITELIST.get(_debt_addr)
                if _d_info:
                    _decimals = _d_info.get("decimals", 18)
                    _amount   = _debt_to_cover_raw / (10 ** _decimals)
                    _sym      = _d_info["symbol"]
                    from config import STABLECOINS
                    if _sym in STABLECOINS:
                        _price = 1.0
                    else:
                        from cache.price_cache import get_price
                        _price = get_price(_sym) or 0.0
                    if _price > 0:
                        debt_usd = _amount * _price
            except Exception:
                pass

        # Classify why this borrower wasn't in our DB
        if _coll_addr and _coll_addr not in COLLATERAL_WHITELIST:
            reason_not_in_db = "collateral_not_whitelisted"
        elif _debt_addr and _debt_addr not in DEBT_TOKENS:
            reason_not_in_db = "debt_not_whitelisted"
        else:
            # Tokens are in our whitelist — check if borrower ever appeared in DB
            try:
                _row = db.get_borrower(borrower)
                reason_not_in_db = "in_db_not_watchlisted" if _row else "never_scanned"
            except Exception:
                reason_not_in_db = "never_scanned"

        # WARM P1 #15: borrowers_queue requeue + upsert moved to process_liquidation_call_fast
        # (hot path) so the next-round catch isn't delayed behind cold-RPC analytics.

    # ── watchlist_duration_sec ────────────────────────────────────────────────
    watchlist_duration_sec = None
    if in_watchlist:
        try:
            row = db.get_borrower(borrower)
            if row and row["first_seen"]:
                first_seen_dt = datetime.strptime(row["first_seen"], "%Y-%m-%d %H:%M:%S")
                watchlist_duration_sec = (datetime.now() - first_seen_dt).total_seconds()
        except Exception:
            pass

    # ── was_pre_computed ──────────────────────────────────────────────────────
    was_pre_computed     = 0
    pre_computed_age_sec = None
    if pos is not None:
        try:
            if pos.pre_computed_at > 0.0:
                was_pre_computed     = 1
                pre_computed_age_sec = round(time.time() - pos.pre_computed_at, 1)
        except AttributeError:
            pass

    # ── profit estimate (dust detection) ─────────────────────────────────────
    estimated_profit_usd, would_be_filtered, filter_reason = _compute_profit_estimate(
        debt_usd, liq_bonus, collateral_symbol, debt_symbol
    )

    # Liquidator is decoded from event data by aave_state_listener (non-indexed field).
    competitor = evt.get("liquidator")

    # Best-effort: fetch competitor's gas price from the transaction.
    # Rare path (missed liquidation) — 1 RPC call acceptable for analytics.
    competitor_gas_gwei = None
    # FIX-ATLAS-MISS (2026-07-26): инфра-подпись Atlas достаётся из ТОЙ ЖЕ tx, что и gas —
    # без доп. RPC. Адрес ликвидатора виден и без tx.
    is_atlas = is_atlas_capture(competitor)
    if tx_hash:
        try:
            from services.rpc_cold_pool import get_cold_w3, acquire_cold_slot
            acquire_cold_slot()
            _w3 = get_cold_w3()
            _tx = _w3.eth.get_transaction(tx_hash)
            _gas_price = _tx.get("gasPrice") or _tx.get("maxFeePerGas") or 0
            if _gas_price:
                competitor_gas_gwei = round(_gas_price / 1e9, 4)
            if not is_atlas:
                is_atlas = is_atlas_capture(competitor, _tx.get("to"), _tx.get("input"))
        except Exception:
            pass

    reason = "watchlist_missed" if in_watchlist else "not_discovered"

    # FIX-MISS-GATE-STITCH (2026-06-15): a "watchlist_missed" is NOT necessarily a blind
    # miss — our hot path may have evaluated the position and stopped at a specific gate
    # (e.g. GATE0_same_asset / same_asset_needs_onchain for a price-invariant self-hedge
    # leg). Stitch the most recent gate skip for this borrower so the dashboard shows the
    # real cause instead of "гейт-скип не зафиксирован". Surface it via filter_reason when
    # there is no dust verdict to report there.
    if in_watchlist and not filter_reason:
        try:
            _gs = db.get_recent_gate_skip(borrower, within_sec=180.0)
            if _gs and _gs.get("gate"):
                filter_reason = (
                    f"gated:{_gs['gate']}({_gs.get('skip_reason', '')})"
                    f"@{_gs.get('coll_symbol', '')}/{_gs.get('debt_symbol', '')}"
                )
        except Exception:
            pass

    try:
        db.insert_missed_liquidation({
            "borrower":              borrower,
            "collateral_symbol":     collateral_symbol,
            "debt_symbol":           debt_symbol,
            "debt_usd":              debt_usd,
            "liq_price":             liq_price,
            "watchlist_duration_sec": watchlist_duration_sec,
            "liq_block":             block_number,
            "competitor":            competitor,
            "competitor_gas_gwei":   competitor_gas_gwei,
            "reason":                reason,
            "was_pre_computed":      was_pre_computed,
            "pre_computed_age_sec":  pre_computed_age_sec,
            "estimated_profit_usd":  estimated_profit_usd,
            "would_be_filtered":     1 if would_be_filtered else (0 if would_be_filtered is False else None),
            "filter_reason":         filter_reason,
            "reason_not_in_db":      reason_not_in_db,
            "is_atlas":              1 if is_atlas else 0,
        })
    except Exception:
        pass  # duplicate or DB error — non-critical

    dust_tag   = " [DUST]" if would_be_filtered else ""
    atlas_tag  = " [ATLAS/SVR — не промах]" if is_atlas else ""
    profit_tag = f" profit≈${estimated_profit_usd:.2f}" if estimated_profit_usd is not None else ""
    why_tag    = f" why={reason_not_in_db}" if reason_not_in_db else ""
    print(
        f"[LIQ_MONITOR] MISSED{dust_tag}{atlas_tag} {borrower[:10]}... "
        f"block={block_number} tx={tx_hash[:16] if tx_hash else '?'}... "
        f"reason={reason}{why_tag} debt=${debt_usd:.0f}{profit_tag} "
        f"pre_computed={'YES' if was_pre_computed else 'NO'} "
        f"competitor={competitor or 'unknown'} gas={competitor_gas_gwei or '?'}gwei"
    )

    # WARM P1 #15: FIX-4 (2026-05-23, BUG-AUDIT-G) HOT-requeue + 30s cooldown moved to
    # process_liquidation_call_fast — it must fire IMMEDIATELY (before any cold-RPC
    # analytics) so sniper doesn't keep firing into a now-non-liquidatable position
    # during a cascade (PROLIV 2026-05-22: 0xc376147C fired 18+ times after a competitor
    # took it). Doing it here, at the end of the analytics body, defeated that goal.


def _requeue_after_liq(borrower: str, in_watchlist: bool) -> None:
    """WARM P1 #15: catch residual debt after a partial (close-factor 50%) liquidation.
    in_watchlist → HOT requeue for fresh HF/liq_price + 30s sniper cooldown (so it doesn't
    fire on the stale pre-liq liq_price); not in watchlist → light borrowers_queue requeue."""
    if in_watchlist:
        try:
            from queues.positions_queue import add_addresses as _qadd, PRIORITY_HOT as _PHOT
            _qadd([borrower], priority=_PHOT)
        except Exception:
            pass
        try:
            from services.receipt_collector import set_cooldown as _set_cd
            _set_cd(borrower, 30.0)
        except Exception:
            pass
    else:
        try:
            from queues.borrowers_queue import add_borrowers as _add_to_queue, PRIORITY_HOT
            _add_to_queue([borrower], priority=PRIORITY_HOT)  # post-competitor-liq, next round
            db.upsert_borrower(borrower, hf=None, debt_usd=None, coll_usd=None)
        except Exception:
            pass


def _is_in_watchlist(borrower: str) -> bool:
    for positions in snapshot().values():
        if borrower in positions:
            return True
    return False


def process_liquidation_call_fast(evt: dict) -> None:
    """WARM P1 #15 HOT path (runs inline in aave_state_worker). 0 RPC / 0 cold-slot:
    dedup on (tx_hash, borrower), then immediately requeue/cooldown OUR positions, then
    hand competitor analytics to the background queue. NEVER blocks on a cold-slot."""
    borrower = evt.get("borrower")
    tx_hash  = evt.get("tx_hash", "")
    if not borrower:
        return

    # §3: dedup on (tx_hash, borrower) so a multi-borrower competitor tx isn't collapsed.
    _key = (tx_hash, borrower)
    if tx_hash and _key in _seen_keys:
        return
    if tx_hash:
        _seen_keys[_key] = None
        while len(_seen_keys) > _MAX_SEEN:
            _seen_keys.popitem(last=False)   # P2 #30: evict OLDEST (FIFO)

    # Our own recent attempt → this is our liquidation, not a competitor's: skip
    # requeue + analytics (preserves original process_liquidation_call semantics).
    try:
        if db.bot_executed_liquidation_recently(borrower):
            return
    except Exception:
        pass

    in_watchlist = _is_in_watchlist(borrower)
    _requeue_after_liq(borrower, in_watchlist)   # CRITICAL: before any analytics

    # Background competitor analytics (cold-RPC gas fetch + missed_liquidation DB).
    try:
        _analytics_queue.put_nowait(evt)
    except _q.Full:
        global _analytics_dropped
        _analytics_dropped += 1  # no silent cap — surfaced via get_analytics_stats()


def liquidation_analytics_worker() -> None:
    """WARM P1 #15: low-priority consumer of competitor analytics. Its latency/death
    does NOT affect the hot-path requeue (already done in process_liquidation_call_fast)."""
    print("[LIQ_ANALYTICS] started")
    while not KILL_EVENT.is_set():
        try:
            evt = _analytics_queue.get(timeout=5.0)
        except _q.Empty:
            _health.heartbeat("liquidation_analytics")  # tick even on a quiet market
            continue
        try:
            _process_liquidation_analytics(evt)
        except Exception as e:
            print(f"[LIQ_ANALYTICS] error: {e}")
        _health.heartbeat("liquidation_analytics")


def get_analytics_stats() -> dict:
    """WARM P1 #15 observability: queue depth + dropped count (for /workers / status)."""
    return {"queue_depth": _analytics_queue.qsize(), "dropped": _analytics_dropped}


def process_liquidation_call(evt: dict) -> None:
    """Back-compat SYNCHRONOUS entry (tests / direct callers). Production uses
    process_liquidation_call_fast + liquidation_analytics_worker. Dedups on tx_hash
    (legacy _seen_tx_hashes) then runs the analytics body inline."""
    borrower = evt.get("borrower")
    tx_hash  = evt.get("tx_hash", "")
    if not borrower:
        return
    if tx_hash and tx_hash in _seen_tx_hashes:
        return
    if tx_hash:
        _seen_tx_hashes[tx_hash] = None
        while len(_seen_tx_hashes) > _MAX_SEEN:
            _seen_tx_hashes.popitem(last=False)   # P2 #30: evict OLDEST (FIFO)
    _process_liquidation_analytics(evt)
