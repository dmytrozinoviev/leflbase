"""
attack_window_refresh_worker — event-driven liq_price refresh for near-liquidatable positions.

Problem: all position refreshes go through positions_queue → breakdown_worker.
With 16K+ queue items, even HOT-priority positions wait 30+ minutes for a fresh
liq_price — causing STALE_BLOCK to block execution.

Solution: wake on the same price events that trigger sniper_loop (not a fixed timer).
When a PRICE_UPDATE arrives for asset X, immediately Multicall3-refresh all
watchlist positions for X with HF < _HF_GATE that have a stale liq_price.

Per-asset cooldown (_ASSET_COOLDOWN_SEC=10s): Binance fires every 10-30ms for WETH.
Without cooldown, each tick would trigger a Multicall3 call.

Fallback sweep (60s timeout): if market is quiet and no events fire, scan all
stale positions missed by the asset-filtered path.

RPC: a single keep-alive Multicall3 read against a Base RPC provider, with a second
provider as a one-shot fallback on error. Both are read-only getUserAccountData.
Alchemy is deliberately NOT used here — the one paid key in this codebase is scoped
to exactly three roles (RPC_RECEIPT / WS_ORACLE / RPC_FLASHBLOCKS_PRECONF_WS, see
config.py), none of which is a general read path like this one.

Provider is reused across cycles (keep-alive → ~50ms aggregate3(15)). A short
(connect, read) timeout makes a stuck socket fail fast; the provider is rebuilt on
any error and a 10s outer deadline guarantees the loop never hangs.

History: this worker previously carried a circuit breaker + round-robin fallback pool +
nested call-timeout executor + direct single-call fallback + Connection:close. That
machinery was built to survive "RPC timeouts" that were actually CPU-credit throttling
on the old t3.medium (steal 80%). After resize to c6i.xlarge (dedicated 4 vCPU), a
single keep-alive aggregate3 is ~50ms and the machinery was removed (see
docs/2026-05-26_ROOT_CAUSE_CPU_THROTTLE.md §9).

After sweep: notify_update(asset) wakes sniper immediately (Variant A).
"""

import concurrent.futures
import threading
import time

from eth_abi import encode as _abi_encode, decode as _abi_decode
from web3 import Web3

import config
from cache import watchlist_cache
from services import base_time as _base_time
from cache.price_cache import (
    get_oracle_price,
    get_last_http_confirmed_oracle_price,
    get_applied_oracle_price,
    get_price,
    notify_update as _notify_update,
    wait_for_attack_refresh,
)
from queues.positions_queue import add_addresses, PRIORITY_HOT, PRIORITY_WARM
from cache.position_cache import safe_age, apply_update as _pos_apply
from cache.sniper_targets import is_target as _is_sniper_target, add_target as _add_sniper_target

# ── RPC provider (read-only Multicall3 getUserAccountData) ─────────────────────
# le-base Phase 6 cleanup (2026-08-11): primary was still config.RPC_LAVA, an
# Arbitrum-era choice — config.py marks it "unverified on Base" and it defaults
# to "" (empty URL) there, so every cycle's primary call was silently failing
# and falling back to RPC_NATIVE on every single call (masked by the try/except
# below, no hard failure — but a wasted round-trip every cycle).
# Phase 6 review fix (2026-08-11): the first replacement (RPC_ANKR) reproduced
# the exact same bug — rpc.ankr.com/base answers every request, read or write,
# with -32000 "Unauthorized: You must authenticate your request with an API key"
# (verified live 2026-08-11; three other files already carry the note
# "Ankr — API key disabled 2026-06-23": services/rpc_cold_pool.py,
# services/rpc_protocol_pool.py, workers/position_breakdown_worker.py).
# Now RPC_PUBLICNODE — the only free Base provider in the pool verified live on
# both eth_blockNumber and eth_sendRawTransaction. Provisional: the proper
# provider→path allocation lands with the dedicated RPC-map session (see
# docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §6.4).
# Both reused across cycles. Short (connect, read) timeout → fast-fail, no hang.
_PRIMARY_URL  = config.RPC_PUBLICNODE  # publicnode — live-verified Base provider
_FALLBACK_URL = config.RPC_NATIVE      # Base Native — fallback only
_RPC_TIMEOUT  = (3.0, 4.0)            # (connect, read) seconds

_w3_lock = threading.Lock()
_w3_primary: "Web3 | None" = None

# Proactive rebuild-on-idle (P1-F9). After a quiet period the keep-alive socket may be
# silently dropped by the CDN (idle-timeout 30-120s) or NAT (no FIN) → the first sweep
# when the market moves eats the full 4s read-timeout before failover, exactly when
# near-liq refresh is most critical. _last_rpc_ok_ts lets us pre-emptively recycle the
# socket after _CONN_MAX_IDLE_SEC, turning that 4s timeout into a ~100ms handshake.
_last_rpc_ok_ts: float = 0.0
_CONN_MAX_IDLE_SEC = 25.0   # < typical CDN keep-alive idle-timeout, with margin


def _make_w3(url: str) -> "Web3":
    return Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": _RPC_TIMEOUT}))


def _get_primary() -> "Web3":
    global _w3_primary
    with _w3_lock:
        if _w3_primary is None:
            _w3_primary = _make_w3(_PRIMARY_URL)
        return _w3_primary


def _get_fallback() -> "Web3 | None":
    # P1-F10: NOT cached. Fallback runs only on primary failure (rare), so a cached
    # socket would idle far longer than primary and be almost always dead at use →
    # another 4s timeout. A fresh socket per use costs one handshake on a rare path.
    if _FALLBACK_URL:
        return _make_w3(_FALLBACK_URL)
    return None


def _reset_primary() -> None:
    """Drop the cached primary provider so the next call opens a fresh socket."""
    global _w3_primary
    with _w3_lock:
        _w3_primary = None


def _mark_rpc_ok() -> None:
    """Record a successful RPC round-trip (primary or fallback) for idle tracking."""
    global _last_rpc_ok_ts
    _last_rpc_ok_ts = time.time()


def _ensure_fresh_primary(now: float) -> None:
    """Pre-emptively recycle the primary socket if it has been idle past the CDN
    keep-alive window — turns a reactive 4s read-timeout on a dead socket into a
    ~100ms handshake on the worst-time first sweep after market silence."""
    if _last_rpc_ok_ts and now - _last_rpc_ok_ts > _CONN_MAX_IDLE_SEC:
        _reset_primary()


_GET_ACCOUNT_SELECTOR = Web3.keccak(text="getUserAccountData(address)")[:4]

# ── Base block-time audit всех тайминг-констант файла (Phase 6 review, 2026-08-11) ──
# Phase 5 пропустила этот файл целиком, Phase 6 пересчитала часть. Чтобы это не
# переоткрывали в третий раз — здесь разбор КАЖДОЙ временной константы модуля.
#
# Критерий: константу надо умножать на 8 (0.25s→2.0s) ТОЛЬКО если она выражает
# «сколько блоков подождать». Если она выражает сетевое время, квоту RPC (req/s),
# ритм Chainlink или человеческий таймаут — она chain-agnostic и трогать её нельзя,
# слепой ×8 там был бы восьмикратной регрессией свежести без всякой экономии.
#
#   ПЕРЕСЧИТАНЫ (block-derived):
#     _SAME_ASSET_HF_STALE_SEC / _HF_STALE_FAST  — re-seed бессмыслен до нового блока
#     _SAME_ASSET_SEED_SEC / _SEED_FAST_SEC      — каданс опроса, привязан к блоку
#     predictive_arm_loop._b_delta               — перевод t_cross в номер блока
#
#   ОСТАВЛЕНЫ КАК ЕСТЬ (wall-clock, chain-agnostic) — проверено поимённо:
#     _RPC_TIMEOUT (3.0, 4.0)      сетевые таймауты сокета
#     _CONN_MAX_IDLE_SEC 25.0      idle keep-alive окно провайдера
#     _STALE_THRESHOLD 5.0         уже > одного блока Base; ужесточать нечего,
#                                  реальный лимитер — _ASSET_COOLDOWN_SEC ниже
#     _ASSET_COOLDOWN_SEC 10.0     троттл RPC-квоты; триггер свипа — ценовое
#                                  событие Chainlink, тоже wall-clock
#     _FALLBACK_TIMEOUT 60.0       страховка на тихом рынке
#     _SWEEP_DEADLINE_SEC 10.0     выведен из _RPC_TIMEOUT (4s primary + 4s fallback)
#     _STALE_PRIORITY_AGE_SEC 90.0 привязан к Gate 9 (sniper_state
#                                  .LIQ_PRICE_MAX_AGE_SEC=120.0) — держать НИЖЕ него;
#                                  ⚠️ сам порог 120.0 под Base ещё не пересматривался
#     _NO_LIQ_REQUEUE_SEC / _MIN_AGE 120.0, _NO_LIQ_ZOMBIE_EVICT_SEC 86400.0,
#     _RPC_FAIL_REQUEUE_SEC 45.0, _STALE_HF_EVICT_SEC 1800.0, _STALE_HF_LOOP_SEC 60.0
#                                  — retry/eviction-бухгалтерия часового масштаба
#
#   НЕ ВРЕМЯ (счётчики/пороги): _HF_GATE, _BATCH_SIZE, _MAX_CANDIDATES,
#     _SAME_ASSET_SEED_MAX, _SAME_ASSET_RATIO_GATE/_HOT_RATIO/_HOT_HF, _EVICT_HEALTHY_HF

_HF_GATE            = 1.30   # covers full WARM+COLD tier (HF<1.30 = full watchlist proactive refresh)
_STALE_THRESHOLD    = 5.0    # refresh if liq_price_updated_at older than this
_ASSET_COOLDOWN_SEC = 10.0   # min seconds between refreshes for the same asset
_FALLBACK_TIMEOUT   = 60.0   # wait_for_attack_refresh timeout — quiet-market safety net
_BATCH_SIZE         = 15     # sub-calls per aggregate3
_MAX_CANDIDATES     = 100    # cap per sweep; urgency-sorted (FIX-4.3: boundary first, zombies tail)
                             # P1 audit 2026-05-26: 15→30 covers WARM tail (1.15–1.30 tier)
                             # 2026-06-05: 40→60 — logs showed 40/40 hits (cap saturated)
                             # 2026-06-05: 60→100 — cascade showed 60/60 hits; 7 batches of 15 ≈ 100ms
# BUG-STALE-CAP (2026-06-09): with 4000+ watchlist positions, correlated-pair positions
# (oracle_p/liq ≈ 0.997) are consistently ranked 101+ in the urgency sort → never refreshed
# → liq_price_updated_at grows to 1000s → Gate 9 (120s) blocks all fires.
# Fix: reserve _STALE_PRIORITY_SLOTS for positions aged > _STALE_PRIORITY_AGE_SEC,
# guaranteeing any position stale > 90s gets a slot regardless of urgency rank.
_STALE_PRIORITY_AGE_SEC = 90.0  # below Gate 9's LIQ_PRICE_MAX_AGE_SEC=120s
_STALE_PRIORITY_SLOTS   = 20    # reserved slots (out of _MAX_CANDIDATES=100)

_MULTICALL3_ADDR = "0xcA11bde05977b3631167028862bE2a173976CA11"

_AGGREGATE3_ABI = [{
    "inputs": [{"components": [
        {"name": "target",       "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData",     "type": "bytes"},
    ], "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success",    "type": "bool"},
        {"name": "returnData", "type": "bytes"},
    ], "name": "returnData", "type": "tuple[]"}],
    "stateMutability": "view",
    "type": "function",
}]

_last_refreshed: dict[str, float] = {}  # asset → wall-clock of last refresh start
_cooldown_lock = threading.Lock()

# price_cache emits WETH and LST ratio symbols, while watchlist_cache buckets use
# collateral symbols (wstETH/rETH/weETH). Expand source events into affected buckets
# so LST HOT positions do not age out while only WETH is moving.
_LST_COLLATERALS = ("wstETH", "rETH", "weETH")
_RATIO_TO_COLLATERAL = {
    "wstETH_ETH": "wstETH",
    "rETH_ETH": "rETH",
    "weETH_ETH": "weETH",
}


def _expand_target_assets(assets: list[str]) -> list[str]:
    out: set[str] = set()
    for asset in assets:
        coll = _RATIO_TO_COLLATERAL.get(asset, asset)
        out.add(coll)
        if asset == "WETH":
            out.update(_LST_COLLATERALS)
        elif asset in _RATIO_TO_COLLATERAL:
            out.add("WETH")
    return list(out)


# Single-active-sweep guard + hard outer deadline. The loop submits _run_sweep to a
# 1-worker executor and waits with a 10s deadline (primary 4s + fallback 4s + overhead).
# A fast-fail provider means a stuck sweep drains within ~8s; the guard skips a new
# cycle while a previous one is (rarely) still running, so sweeps never pile up.
_SWEEP_DEADLINE_SEC = 10.0
_sweep_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="attack_sweep"
)
_sweep_current_future: "concurrent.futures.Future | None" = None
_sweep_id: int = 0
_sweep_id_lock = threading.Lock()


def _next_sweep_id() -> int:
    global _sweep_id
    with _sweep_id_lock:
        _sweep_id += 1
        return _sweep_id


# Positions with liq_price=0 are skipped by attack_refresh (no ratio to refresh). If
# breakdown keeps failing they would stay in watchlist as unresolvable zombies — requeue
# to PRIORITY_HOT every _NO_LIQ_REQUEUE_SEC so breakdown retries.
# P0 audit 2026-05-26: if breakdown never resolves liq_price after 24h → zombie eviction.
# Typical zombie: corrupted liq_price_updated_at=0 → age≈56y, breakdown can't find position.
_no_liq_requeue: dict[str, float] = {}  # borrower → last requeue wall-clock
_NO_LIQ_REQUEUE_SEC    = 120.0
_NO_LIQ_MIN_AGE_SEC    = 120.0
_NO_LIQ_ZOMBIE_EVICT_SEC = 86400.0  # 24h — evict if breakdown permanently stuck


def _evict_zombie(borrower: str, coll_sym: str, age_lp: float) -> None:
    """Remove a zombie position (liq_price=0, age>24h) from watchlist and mark inactive in DB."""
    print(
        f"[ATTACK_REFRESH] ZOMBIE_EVICT {borrower[:10]} coll={coll_sym} "
        f"age={age_lp:.0f}s → removing from watchlist + mark_inactive"
    )
    _no_liq_requeue.pop(borrower, None)
    try:
        from cache.watchlist_cache import remove_position as _rm_pos
        _rm_pos(coll_sym, borrower)
    except Exception as _e:
        print(f"[ATTACK_REFRESH] ZOMBIE_EVICT remove_position failed: {_e}")
    try:
        from db.database import mark_borrower_inactive as _mark_inactive
        _mark_inactive(borrower)
    except Exception as _e:
        print(f"[ATTACK_REFRESH] ZOMBIE_EVICT mark_inactive failed: {_e}")

# On RPC failure, requeue affected candidates into breakdown (short throttle) so HOT
# positions are not left stale until the 900s watchdog.
_rpc_fail_requeue: dict[str, float] = {}
_RPC_FAIL_REQUEUE_SEC = 45.0


def _requeue_failed_candidates(batch: list[tuple], reason: str) -> None:
    now = time.time()
    hot: list[str] = []
    warm: list[str] = []
    for borrower, coll_sym, pos in batch:
        last = _rpc_fail_requeue.get(borrower, 0.0)
        if now - last < _RPC_FAIL_REQUEUE_SEC:
            continue
        _rpc_fail_requeue[borrower] = now
        liq = getattr(pos, "liq_price", 0.0) or 0.0
        oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
        ratio = (oracle_p / liq) if (oracle_p > 0 and liq > 0) else 99.0
        if ratio < 1.02:
            hot.append(borrower)
        else:
            warm.append(borrower)
    if hot:
        add_addresses(hot, priority=PRIORITY_HOT)
    if warm:
        add_addresses(warm, priority=PRIORITY_WARM)
    if hot or warm:
        print(
            f"[ATTACK_REFRESH] REQUEUE rpc_fail {reason}: "
            f"HOT={len(hot)} WARM={len(warm)} → breakdown"
        )


def _aggregate3(w3: "Web3", calls: list) -> list:
    mc = w3.eth.contract(
        address=Web3.to_checksum_address(_MULTICALL3_ADDR),
        abi=_AGGREGATE3_ABI,
    )
    return mc.functions.aggregate3(calls).call()


def _get_candidates(scan_syms: list[str], now: float) -> list[tuple]:
    """Return (borrower, coll_sym, pos) for stale attack-window positions."""
    snap = watchlist_cache.snapshot()
    seen = set()
    out  = []  # (borrower, coll_sym, pos, age)

    for coll_sym in scan_syms:
        positions = snap.get(coll_sym, {})
        if not positions:
            continue
        oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
        if oracle_p <= 0:
            continue

        for borrower, pos in positions.items():
            if borrower in seen:
                continue
            liq = pos.liq_price or 0.0
            if liq <= 0:
                # liq_price=0 positions are skipped forever if breakdown keeps failing.
                # Requeue to PRIORITY_HOT every 120s so breakdown retries.
                # Auto-evict zombie: age > 24h means breakdown permanently stuck (corrupted timestamp).
                age_lp = safe_age(pos.liq_price_updated_at, now=now)
                if age_lp > _NO_LIQ_ZOMBIE_EVICT_SEC:
                    _evict_zombie(borrower, coll_sym, age_lp)
                    continue
                if age_lp > _NO_LIQ_MIN_AGE_SEC:
                    last_rq = _no_liq_requeue.get(borrower, 0.0)
                    if now - last_rq >= _NO_LIQ_REQUEUE_SEC:
                        _no_liq_requeue[borrower] = now
                        add_addresses([borrower], priority=PRIORITY_HOT)
                        print(f"[ATTACK_REFRESH] REQUEUE no_liq_price {borrower[:10]} coll={coll_sym} age={age_lp:.0f}s → HOT breakdown")
                continue
            if oracle_p / liq >= _HF_GATE:
                continue
            age = safe_age(pos.liq_price_updated_at, now=now)
            if age < _STALE_THRESHOLD:
                continue
            seen.add(borrower)
            out.append((borrower, coll_sym, pos, age))

    # Dual-bucket selection (BUG-STALE-CAP fix):
    # With 4000+ watchlist positions, a pure urgency sort can leave correlated-pair
    # positions (oracle_p/liq ≈ 0.997) permanently outside the 100-slot cap while
    # more-urgent positions fill all slots → liq_price_updated_at grows to 1000s+ →
    # Gate 9 (LIQ_PRICE_MAX_AGE_SEC=120s) blocks all fires indefinitely.
    #
    # Solution: reserve _STALE_PRIORITY_SLOTS for positions aged > _STALE_PRIORITY_AGE_SEC
    # (sorted oldest-first). This guarantees any position stale > 90s is refreshed within
    # the next sweep regardless of urgency rank. Remaining slots use the normal urgency sort.
    stale_prio = [t for t in out if t[3] >= _STALE_PRIORITY_AGE_SEC]
    normal     = [t for t in out if t[3] <  _STALE_PRIORITY_AGE_SEC]
    stale_prio.sort(key=lambda t: t[3], reverse=True)  # oldest first → longest-blocked get priority
    # FIX-4.3 (C8): urgency = близость ratio к 0.999 снизу, зомби (ratio<0.97) в хвост.
    # Старый sort ASC по ratio ставил глубоко подводных зомби (0.3–0.8) первыми в
    # urgency-слоты; свежеликвидируемые boundary (0.998–0.9995) — последними → на
    # каскаде вылетали за cap и Gate 9 блокировал именно лучшие выстрелы.
    def _urgency_key(t):
        _r = (get_oracle_price(t[1]) or get_price(t[1]) or 0.0) / (t[2].liq_price or 1.0)
        return (1 if _r < 0.97 else 0, abs(_r - 0.999))
    normal.sort(key=_urgency_key)

    stale_slots  = min(len(stale_prio), _STALE_PRIORITY_SLOTS)
    normal_slots = _MAX_CANDIDATES - stale_slots
    selected     = stale_prio[:stale_slots] + normal[:normal_slots]

    return [(t[0], t[1], t[2]) for t in selected]


def _run_sweep(target_assets: list[str] | None, sweep_id: int) -> None:
    """
    Multicall3-refresh liq_price for stale near-liquidatable positions.

    target_assets: collateral symbols from price event (asset-filtered path),
                   or None for the 60s fallback full scan.
    """
    t0 = time.time()
    snap      = watchlist_cache.snapshot()
    scan_syms = target_assets if target_assets is not None else list(snap.keys())
    candidates = _get_candidates(scan_syms, t0)
    if not candidates:
        return

    # Recycle a stale-idle primary socket before the first aggregate3 of this sweep.
    _ensure_fresh_primary(t0)

    pool_addr = Web3.to_checksum_address(config.AAVE_POOL_ADDRESS)
    updated   = 0
    refreshed_assets: set[str] = set()

    from analysis.debt_side_utils import is_correlated_debt_pair as _is_corr
    from cache.position_cache import record_onchain_hf as _rec_hf
    try:
        from analysis.watchlist_health_monitor import touch_position as _touch_hm
    except Exception:
        _touch_hm = None

    for batch_start in range(0, len(candidates), _BATCH_SIZE):
        batch = candidates[batch_start : batch_start + _BATCH_SIZE]
        calls = [
            {
                "target":       pool_addr,
                "allowFailure": True,
                "callData":     _GET_ACCOUNT_SELECTOR + _abi_encode(
                    ["address"], [Web3.to_checksum_address(b)]
                ),
            }
            for b, _, _ in batch
        ]

        results = None
        try:
            results = _aggregate3(_get_primary(), calls)
            _mark_rpc_ok()
        except Exception:
            # Primary failed — drop its socket, try publicnode once.
            _reset_primary()
            fb = _get_fallback()
            if fb is not None:
                try:
                    results = _aggregate3(fb, calls)
                    _mark_rpc_ok()
                except Exception as exc_fb:
                    print(f"[ATTACK_REFRESH] sweep #{sweep_id}: primary+fallback failed: {exc_fb}")
        if results is None:
            _requeue_failed_candidates(batch, "rpc_fail")
            continue

        now2 = time.time()
        for i, (success, data) in enumerate(results):
            if not success or not data:
                continue
            borrower, coll_sym, pos = batch[i]
            try:
                acc = _abi_decode(
                    ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"],
                    data,
                )
            except Exception:
                continue

            hf_chain   = acc[5] / 1e18
            total_debt = acc[1] / 1e8
            total_coll = acc[0] / 1e8
            current_lt = acc[3] / 10000.0

            if total_debt == 0:
                # Borrower fully repaid — evict the now-stale watchlist entry so it stops
                # producing phantom synthetic-HF alerts (FIX-STALE-HF-EVICT, 2026-06-19).
                _evict_deleveraged(
                    borrower, coll_sym, getattr(pos, "debt_symbol", "") or "",
                    hf_chain, "repaid_full",
                )
                continue

            # FIX-2.1 (slow-sweeper): прокидываем подтверждённый on-chain HF в Position.
            # До фикса hf_chain использовался только для пересчёта liq_price и
            # выбрасывался — gate chain не имел способа узнать, что позиция УЖЕ
            # ликвидируема on-chain (oracle-гейты блокировали её по WS/CEX-прокси).
            _rec_hf(pos, hf_chain, now2)
            if hf_chain < 1.0:
                # Будим sniper_targets-путь scan_loop — он пропускает sweeper-позиции
                # через _sweeper_confirmed() даже при кривом liq_price (multi-collateral).
                try:
                    from cache.sniper_targets import add_target as _sw_target
                    _sw_target(borrower, ttl=15)
                except Exception:
                    pass

            oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
            if oracle_p <= 0:
                continue

            # BUG-ORACLE-LAG: use the HTTP-confirmed oracle price (matches what Aave's
            # on-chain oracle used to compute hf_chain) instead of oracle_price_cache
            # (which may already carry round N+1 from WS, 50–500ms ahead of on-chain).
            # Without this, liq_price = oracle_ws + debt*(1-hf_onchain)/denom uses
            # mismatched inputs: ws_price vs aave_oracle_price → liq_price off by
            # (oracle_ws - oracle_aave) ≈ -$0.30 for AAVE → oracle gate falsely blocks
            # a liquidatable position (oracle_ws > wrong_liq_price → BLOCKED).
            oracle_p_confirmed = get_last_http_confirmed_oracle_price(coll_sym) or oracle_p
            # FIX-LIQ-FORMULA-DUAL (2026-07-26, рецидив attempt 826 ARB/LINK): для
            # DualAggregator-активов hf_chain посчитан Aave по applied SVR-цене, а
            # HTTP-confirmed = Chainlink-раунд (опережает на 2s-3min). Смешение даёт
            # liq_price, завышенный на весь SVR-гэп → Gate 12/12s «подтверждают»
            # фантом (кейс 0x027D 16:26:20: liq 0.0826854 vs TRUE 0.0825944).
            # Числитель обязан быть той же ценой, что в знаменателе hf_chain.
            if coll_sym in getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset()):
                _applied = get_applied_oracle_price(coll_sym, max_age_s=10.0)
                if _applied and _applied > 0:
                    oracle_p_confirmed = _applied

            eff_lt = current_lt if 0.0 < current_lt <= 1.0 else 0.825
            denom  = pos.collateral_amount * eff_lt
            # FIX-4.2b (C9b): убрана подмена pos.collateral_amount = total_coll/oracle_p.
            # Весь портфель пересчитывался как один best-актив → знаменатель завышен →
            # liq_price слишком ВЫСОКИЙ → преждевременные выстрелы → not_liquidatable.
            # Срабатывало ровно для HOT multi-collateral позиций. При denom<=0 ниже
            # сработает консервативный fallback oracle_p_confirmed/hf_chain
            # (занижает liq_price — безопасно, sniper считает HF>1 и oracle gate блокирует).

            # FIX-5.1: same-asset пара (coll==debt) — HF price-инвариантен, формула
            # с ценовым знаменателем невалидна → сразу oracle/hf (как в fetcher).
            if getattr(pos, "debt_symbol", "") == coll_sym:
                new_liq = 0.0
            else:
                new_liq = (
                    oracle_p_confirmed + total_debt * (1.0 - hf_chain) / denom
                    if denom > 0 else 0.0
                )
            if new_liq <= 0 and hf_chain > 0:
                new_liq = oracle_p_confirmed / hf_chain
            if new_liq <= 0:
                continue

            # Этап 1.1: мутация живой Position — через единый сеттер (apply_update).
            _pos_apply(
                pos, _stream="pos_liq_refresh",
                liq_price=new_liq,
                liq_price_updated_at=now2,
                liq_price_breakdown_at=now2,
            )

            # Sync liquidation_index so get_nearest() ranking uses the fresh liq_price.
            # Without this, the index retains stale breakdown liq_prices → zombie positions
            # (old high liq_price from past era) rank above freshly-liquidatable positions →
            # phase1 get_nearest(500) iterates only zombies, finds no presigned candidates.
            try:
                from cache.liquidation_index import add_position as _ari_add
                _ari_add(coll_sym, borrower, pos)
            except Exception:
                pass

            # BUG-CROSS-LST (2026-06-09): do NOT recompute corr_ratio_liq here.
            # attack_window_refresh only has new_liq (from getUserAccountData) but NOT
            # debt_tokens or total_debt_usd individually → can't use the correct formula
            # (liq_price × debt_tokens / total_debt_usd). Using new_liq / oracle_debt_price
            # mixes Aave oracle prices (new_liq) with our WS cache (anchor_p) → WETH ratio
            # bleeds through when Aave oracle and WS cache have different WETH prices →
            # corr_ratio_liq corrupted → Gate 11 false positives.
            # corr_ratio_liq is a structural ratio (WETH-independent) set by breakdown_worker
            # which has full position data. It stays valid until position structure changes.
            # if _is_corr(coll_sym, pos.debt_symbol):
            #     _anchor_p = get_oracle_price(pos.debt_symbol) or get_price(pos.debt_symbol) or 0.0
            #     if _anchor_p > 0:
            #         pos.corr_ratio_liq = new_liq / _anchor_p

            refreshed_assets.add(coll_sym)
            updated += 1
            # Notify health monitor so WATCHDOG doesn't see fresh positions as stale.
            if _touch_hm:
                try:
                    _touch_hm(borrower)
                except Exception:
                    pass

    # Variant A: wake sniper immediately after liq_price update instead of waiting
    # for the next organic Binance tick. Per-asset cooldown (10s) blocks the re-wake.
    for asset in refreshed_assets:
        _notify_update(asset)

    elapsed = (time.time() - t0) * 1000
    tag = f"assets={','.join(target_assets)}" if target_assets else "fallback-all"
    print(
        f"[ATTACK_REFRESH] cycle #{sweep_id} ({tag}): "
        f"{updated}/{len(candidates)} refreshed HF<{_HF_GATE} | {elapsed:.0f}ms"
    )


# ── Same-asset immediate seed (FIX-SAME-ASSET-SWEEP-SEED, 2026-06-15) ───────────
# Same-asset positions (coll==debt: WETH/WETH, USDC/USDC, …) are price-invariant —
# they go liquidatable ONLY via slow interest accrual, and they fire ONLY via the
# sweeper path (FIX-5.1, gate same_asset_needs_onchain), which needs a fresh
# onchain_hf<1 seed from getUserAccountData.
#
# The main sweep above seeds onchain_hf ONLY when a PRICE event for the collateral
# fires AND the 10s asset-cooldown allows it. For an accrual crossing there is often
# NO price event for the collateral at all → the seed never arrives and a competitor
# sweeps the position at tx_index=1 in the crossing block (borrower 0xd4b0…, 2026-06-15:
# HF 1.002→<1 with attack_refresh stalled "provider slow"; our first sub-1 read was 16s
# too late). This dedicated loop seeds onchain_hf for near-boundary same-asset positions
# every _SAME_ASSET_SEED_SEC, independent of price events and the asset cooldown. Its own
# RPC socket avoids contention with the main sweep socket.
# Lever-2 adaptive cadence (FIX-MONOTONIC-SWEEP, 2026-06-15): a fixed poll of 6 blocks is
# too coarse to catch an accrual crossing in the crossing block. When a same-asset position
# is RIGHT at the boundary we drop to a ~1-block cadence + a ~1-block stale threshold so
# onchain_hf is re-seeded every ~block, and with Lever-1 (monotonic sub1=0) the sweeper
# fires on the first confirmed sub-1 → same block as the competitor.
# le-base Phase 6 (2026-08-11): rescaled from Arbitrum's 0.25s/block to Base's 2.0s/block
# (печать «~B+k» с С4b — services/base_time.step_at). Phase 6 review fix (same day) corrected WHICH constants carry the
# block scaling. The first pass block-scaled the loop's sleep too (SEED_SEC 1.5→12.0),
# which broke predictive-arm: the arm signal (_flag_predictive_imminent, raised
# PREDICTIVE_ARM_IMMINENT_SEC before the projected crossing) is only ever observed on this
# loop's NEXT wake-up, so a sleep longer than the arm window lets the crossing pass
# entirely between two wakes — the exact failure Lever-1+Lever-2 exist to prevent.
#
# Correct split — the sleep and the RPC rate are different knobs:
#   • cadence (SEED_SEC / SEED_FAST_SEC) = how fast we NOTICE a position turning hot.
#     Each wake is an in-memory watchlist scan; it issues RPC only for positions the
#     stale gate already admits, so a shorter sleep costs ~nothing. Bounded by two
#     invariants: SEED_FAST_SEC ≈ 1 block (no point polling faster than state changes),
#     and SEED_SEC < config.PREDICTIVE_ARM_IMMINENT_SEC (≥2 wakes inside the arm window).
#   • stale gate (HF_STALE_SEC / HF_STALE_FAST) = the actual RPC governor, and the only
#     thing that genuinely scales with block time — a re-seed is pointless before a new
#     block exists. This is where Phase 5 §5.2's ×8 rescale belongs, and it stays.
_SAME_ASSET_SEED_SEC      = 4.0   # idle/far cadence — 2 blocks; in-memory scan, RPC gated below
_SAME_ASSET_SEED_FAST_SEC = 2.0   # near-boundary cadence — exactly 1 block
_SAME_ASSET_SEED_MAX      = 15    # cap aggregate3 sub-calls per cycle
_SAME_ASSET_HF_STALE_SEC  = 16.0  # re-seed if onchain_hf older than this (far positions) — 8 blocks
_SAME_ASSET_HF_STALE_FAST = 2.0   # re-seed threshold for hot near-boundary — 1 block
_SAME_ASSET_RATIO_GATE    = 1.02  # only near-boundary (oracle/liq < this) unless flagged
_SAME_ASSET_HOT_RATIO     = 0.997 # ratio ≥ this (within 0.3% below liq) → hot → fast cadence
_SAME_ASSET_HOT_HF        = 1.004 # onchain_hf < this (within 0.4% above 1) → hot → fast cadence
# FIX-SEED-DECOUPLE (2026-06-15): admit a same-asset position by its OWN fresh onchain_hf
# (not only by the price-derived oracle/liq ratio). For coll==debt the price is invariant,
# so a frozen breakdown liq_price keeps oracle/liq stuck > _SAME_ASSET_RATIO_GATE regardless
# of the true HF → the position silently drops out of the candidate set and is only re-found
# when the price-event-driven main sweep happens to refresh liq_price. That reintroduces the
# very price-event coupling this loop exists to remove (verified on 0xd4b0: stale liq=1764,
# oracle/liq=1.026 > 1.02, seed loop stopped emitting for the leg). Admitting by onchain_hf
# below this window is self-correcting: the next seed refreshes onchain_hf and a recovered
# position (HF back above the window) drops out on its own one cycle later.
_SAME_ASSET_SEED_HF_WINDOW = 1.05

_w3_seed: "Web3 | None" = None


def _get_seed_w3() -> "Web3":
    global _w3_seed
    if _w3_seed is None:
        _w3_seed = _make_w3(_PRIMARY_URL)
    return _w3_seed


def _reset_seed_w3() -> None:
    global _w3_seed
    _w3_seed = None


def _same_asset_seed_candidates(now: float) -> tuple[list[tuple], bool]:
    """Return (candidates, any_hot).

    candidates: (borrower, coll_sym, pos) for near-boundary same-asset positions whose
    onchain_hf needs a (re)seed. any_hot: True if at least one candidate is right at the
    boundary → caller polls at the fast sub-second cadence next cycle."""
    snap = watchlist_cache.snapshot()
    out: list[tuple] = []
    seen: set = set()
    any_hot = False
    same_syms = getattr(config, "SAME_ASSET_SYMBOLS", set())
    for coll_sym in same_syms:
        positions = snap.get(coll_sym, {})
        if not positions:
            continue
        oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
        for borrower, pos in positions.items():
            if borrower in seen:
                continue
            if getattr(pos, "debt_symbol", "") != coll_sym:
                continue  # not same-asset
            liq = getattr(pos, "liq_price", 0.0) or 0.0
            ratio = (oracle_p / liq) if (oracle_p > 0 and liq > 0) else 99.0
            _hf_oc = getattr(pos, "onchain_hf", 0.0) or 0.0
            # Phase 3: a predictive-imminent borrower (t_cross < PREDICTIVE_ARM_IMMINENT_SEC,
            # projected from Aave rates) is seeded/hot even before the liq-ratio crosses the
            # near-boundary gate — that is the whole point of arming the crossing block ahead.
            _imminent = _is_predictive_imminent(borrower, now)
            # FIX-SEED-DECOUPLE: a fresh onchain_hf inside the seed window admits the position
            # regardless of the (possibly frozen) price-derived ratio — decouples from price events.
            _hf_admit = 0.0 < _hf_oc < _SAME_ASSET_SEED_HF_WINDOW
            # Seed near boundary OR sniper-target (gate fired) OR armed OR self-measured near 1.
            if (ratio >= _SAME_ASSET_RATIO_GATE and not _is_sniper_target(borrower)
                    and not _imminent and not _hf_admit):
                continue
            # Hot = right at the boundary (by liq-ratio or a fresh onchain_hf near 1) or armed.
            hot = _imminent or ratio >= _SAME_ASSET_HOT_RATIO or (0.0 < _hf_oc < _SAME_ASSET_HOT_HF)
            # Adaptive stale threshold: re-seed hot positions every ~block, far ones every 2s.
            stale_gate = _SAME_ASSET_HF_STALE_FAST if hot else _SAME_ASSET_HF_STALE_SEC
            if now - (getattr(pos, "onchain_hf_at", 0.0) or 0.0) < stale_gate:
                continue
            seen.add(borrower)
            out.append((borrower, coll_sym, pos))
            if hot:
                any_hot = True
            if len(out) >= _SAME_ASSET_SEED_MAX:
                return out, any_hot
    return out, any_hot


def same_asset_seed_loop() -> None:
    """Entry point — daemon thread started from main.py."""
    from cache.position_cache import record_onchain_hf as _rec_hf
    print(
        f"[ATTACK_REFRESH] same-asset seed loop started "
        f"(every {_SAME_ASSET_SEED_SEC}s, near-boundary coll==debt → onchain_hf)"
    )
    pool_addr = Web3.to_checksum_address(config.AAVE_POOL_ADDRESS)
    _sleep = _SAME_ASSET_SEED_SEC
    while True:
        time.sleep(_sleep)
        _sleep = _SAME_ASSET_SEED_SEC  # default for next cycle unless a hot candidate seen
        try:
            now = time.time()
            cands, any_hot = _same_asset_seed_candidates(now)
            if any_hot:
                _sleep = _SAME_ASSET_SEED_FAST_SEC
            if not cands:
                continue
            calls = [
                {
                    "target":       pool_addr,
                    "allowFailure": True,
                    "callData":     _GET_ACCOUNT_SELECTOR + _abi_encode(
                        ["address"], [Web3.to_checksum_address(b)]
                    ),
                }
                for b, _, _ in cands
            ]
            try:
                results = _aggregate3(_get_seed_w3(), calls)
                _mark_rpc_ok()
            except Exception:
                _reset_seed_w3()
                continue
            now2 = time.time()
            seeded = 0
            sub1 = 0
            for i, (success, data) in enumerate(results):
                if not success or not data:
                    continue
                borrower, coll_sym, pos = cands[i]
                try:
                    acc = _abi_decode(
                        ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"],
                        data,
                    )
                except Exception:
                    continue
                if acc[1] == 0:
                    continue  # total_debt == 0 → repaid; normal eviction handles it
                hf_chain = acc[5] / 1e18
                _rec_hf(pos, hf_chain, now2)
                seeded += 1
                # FIX-SEED-DECOUPLE: keep liq_price self-consistent with the just-measured HF.
                # For coll==debt the breakdown formula is invalid (price-invariant), so — exactly
                # like _run_sweep's FIX-5.1 path — set liq_price = oracle/hf_chain. Without this
                # the loop only ever reads liq_price but never refreshes it, leaving a frozen
                # breakdown value that makes the oracle/liq admission ratio drift away from the
                # true HF (the 0xd4b0 drop-out). With it, ratio ≡ fresh HF every cycle.
                if hf_chain > 0:
                    _oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
                    # FIX-LIQ-FORMULA-DUAL (2026-07-26): hf_chain отражает applied
                    # SVR-цену — числитель должен совпадать с ней, иначе admission
                    # ratio (applied/liq в Gate 12s) съезжает на SVR-гэп.
                    if coll_sym in getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset()):
                        _applied_sa = get_applied_oracle_price(coll_sym, max_age_s=10.0)
                        if _applied_sa and _applied_sa > 0:
                            _oracle_p = _applied_sa
                    if _oracle_p > 0:
                        _new_liq = _oracle_p / hf_chain
                        _pos_apply(
                            pos, _stream="same_asset_seed",
                            liq_price=_new_liq,
                            liq_price_updated_at=now2,
                            liq_price_breakdown_at=now2,
                        )
                        try:
                            from cache.liquidation_index import add_position as _ari_add
                            _ari_add(coll_sym, borrower, pos)
                        except Exception:
                            pass
                if hf_chain < 1.0:
                    sub1 += 1
                    # Wake the sniper targets-path scan_loop immediately so the sweeper
                    # fires once onchain_hf_sub1_since clears SWEEPER_MIN_SUB1_AGE_SEC.
                    try:
                        _add_sniper_target(borrower, ttl=15)
                    except Exception:
                        pass
                    _notify_update(coll_sym)
            if seeded:
                print(
                    f"[ATTACK_REFRESH] same-asset seed: {seeded}/{len(cands)} onchain_hf "
                    f"({sub1} sub-1)"
                )
        except Exception as exc:
            print(f"[ATTACK_REFRESH] same-asset seed loop error: {exc}")


# ── Phase 3: predictive arming by accrual rates (FIX-PREDICTIVE-ARM, 2026-06-15) ─
# Pure same-asset positions (coll==debt) are price-invariant: HF falls smoothly and
# DETERMINISTICALLY by interest accrual alone. Collateral (aToken) grows at the asset's
# currentLiquidityRate (supply APR), variable debt at currentVariableBorrowRate (borrow
# APR). Both rates are stable on a short window (change only on utilization shifts), so
# for HF0 = HF(now) > 1 the crossing time solves in closed form:
#
#     HF(t) = HF0 · (1 + s·dt) / (1 + b·dt)   (prices cancel for coll==debt)
#     HF(t) = 1  ⇒  dt = (HF0 - 1) / (b - HF0·s)
#
# where s, b are the per-second supply/borrow rates. When dt < PREDICTIVE_ARM_IMMINENT_SEC
# we flag the borrower imminent → the same-asset seed loop polls it at the fast (~1-block)
# cadence and the monotonic sweeper (SWEEPER_MONOTONIC_SUB1_AGE_SEC=0) fires on the first
# confirmed sub-1 → inclusion in the crossing block B instead of +1/+16s reactively.
# le-base Phase 6 cleanup (2026-08-11): armed fires now route through the plain
# multi-RPC broadcast race (workers/sniper_broadcast.py) — Kairos EL and its
# profit-dependent bid floor have no Base equivalent; the floor is now a flat
# max($0.5, profit×10%), see workers/decision_worker.py.
# Reactive levers 1+2 still handle everything; this only front-runs the wait for crossing.
_SECONDS_PER_YEAR = 31_536_000.0
_RAY = 1e27

# DataProvider.getReserveData(asset) layout (Aave v3): rates live at fixed indices.
#   [5] = currentLiquidityRate (ray, annual)   [6] = currentVariableBorrowRate (ray, annual)
_DP_RESERVE_DATA_TYPES = (
    "uint256", "uint256", "uint256", "uint256", "uint256",
    "uint256", "uint256", "uint256", "uint256", "uint256", "uint256", "uint40",
)
_GET_RESERVE_DATA_SELECTOR = Web3.keccak(text="getReserveData(address)")[:4]

# symbol → on-chain token address (collateral + debt config maps), for getReserveData.
_ARM_TOKEN_ADDR: dict[str, str] = {}
for _addr_cfg, _info_cfg in {**getattr(config, "COLLATERAL_WHITELIST", {}),
                             **getattr(config, "DEBT_TOKENS", {})}.items():
    _sym_cfg = (_info_cfg or {}).get("symbol")
    if _sym_cfg and _sym_cfg not in _ARM_TOKEN_ADDR:
        _ARM_TOKEN_ADDR[_sym_cfg] = _addr_cfg

# symbol → liquidation bonus fraction (for the est-profit gate when pre_profit unset).
_ARM_LIQ_BONUS: dict[str, float] = {}
for _info_cfg in getattr(config, "COLLATERAL_WHITELIST", {}).values():
    _s = (_info_cfg or {}).get("symbol")
    if _s and _s not in _ARM_LIQ_BONUS:
        _ARM_LIQ_BONUS[_s] = float((_info_cfg or {}).get("liq_bonus", 0.0) or 0.0)

# rate cache: symbol → (supply_per_sec, borrow_per_sec, fetched_at)
_arm_rate_cache: dict[str, tuple] = {}
_arm_rate_lock = threading.Lock()

# predictive-imminent borrowers: borrower → expiry epoch (consumed by the seed loop)
_predictive_imminent: dict[str, float] = {}
_predictive_imminent_lock = threading.Lock()

_w3_arm: "Web3 | None" = None


def _get_arm_w3() -> "Web3":
    global _w3_arm
    if _w3_arm is None:
        _w3_arm = _make_w3(_PRIMARY_URL)
    return _w3_arm


def _reset_arm_w3() -> None:
    global _w3_arm
    _w3_arm = None


def _is_predictive_imminent(borrower: str, now: float) -> bool:
    exp = _predictive_imminent.get(borrower, 0.0)
    return exp > now


def _flag_predictive_imminent(borrower: str, now: float) -> None:
    with _predictive_imminent_lock:
        _predictive_imminent[borrower] = now + getattr(config, "PREDICTIVE_ARM_IMMINENT_SEC", 4.0)
        # opportunistic GC of expired entries (set stays tiny — only ≥$3 same-asset)
        if len(_predictive_imminent) > 64:
            for _b in [k for k, v in _predictive_imminent.items() if v < now]:
                _predictive_imminent.pop(_b, None)


def _est_same_asset_profit(pos, coll_sym: str) -> float:
    """Best-effort liquidation profit (USD). Prefer the simulator's pre_profit; else a
    conservative estimate debt_usd × close_factor × liq_bonus (same-asset has no swap risk)."""
    pp = getattr(pos, "pre_profit", 0.0) or 0.0
    if pp > 0:
        return pp
    debt_usd = getattr(pos, "debt_amount", 0.0) or 0.0   # Position.debt_amount is USD
    if debt_usd <= 0:
        return 0.0
    bonus = _ARM_LIQ_BONUS.get(coll_sym, 0.0)
    return debt_usd * getattr(config, "CLOSE_FACTOR", 0.5) * bonus


def _fetch_reserve_rates(w3: "Web3", syms: list[str], now: float) -> None:
    """One aggregate3 of DataProvider.getReserveData for the given symbols → cache
    (supply_per_sec, borrow_per_sec). Only assets with a stale cache entry are fetched."""
    dp_addr = Web3.to_checksum_address(config.AAVE_DATA_PROVIDER)
    targets = []
    for sym in syms:
        addr = _ARM_TOKEN_ADDR.get(sym)
        if not addr:
            continue
        targets.append((sym, addr))
    if not targets:
        return
    calls = [
        {
            "target":       dp_addr,
            "allowFailure": True,
            "callData":     _GET_RESERVE_DATA_SELECTOR + _abi_encode(
                ["address"], [Web3.to_checksum_address(addr)]
            ),
        }
        for _, addr in targets
    ]
    results = _aggregate3(w3, calls)
    _mark_rpc_ok()
    with _arm_rate_lock:
        for i, (success, data) in enumerate(results):
            if not success or not data:
                continue
            try:
                dec = _abi_decode(_DP_RESERVE_DATA_TYPES, data)
            except Exception:
                continue
            s_per_sec = (dec[5] / _RAY) / _SECONDS_PER_YEAR
            b_per_sec = (dec[6] / _RAY) / _SECONDS_PER_YEAR
            _arm_rate_cache[targets[i][0]] = (s_per_sec, b_per_sec, now)


def _arm_candidates(now: float) -> list[tuple]:
    """(borrower, coll_sym, pos) for same-asset coll==debt positions in the predictive
    window (HF in (1.0, PREDICTIVE_ARM_HF_WINDOW]) worth ≥ PREDICTIVE_ARM_MIN_PROFIT_USD."""
    snap = watchlist_cache.snapshot()
    hf_window = getattr(config, "PREDICTIVE_ARM_HF_WINDOW", 1.03)
    min_profit = getattr(config, "PREDICTIVE_ARM_MIN_PROFIT_USD", 3.0)
    same_syms = getattr(config, "SAME_ASSET_SYMBOLS", set())
    out: list[tuple] = []
    seen: set = set()
    for coll_sym in same_syms:
        positions = snap.get(coll_sym, {})
        if not positions:
            continue
        oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
        for borrower, pos in positions.items():
            if borrower in seen:
                continue
            if getattr(pos, "debt_symbol", "") != coll_sym:
                continue  # pure same-asset only — t_cross is exact here (doc §6.5)
            # HF proxy: for coll==debt liq_price = oracle/HF ⇒ oracle/liq ≈ HF. Use the
            # freshest onchain_hf if we have it, else the liq-ratio.
            _hf_oc = getattr(pos, "onchain_hf", 0.0) or 0.0
            liq = getattr(pos, "liq_price", 0.0) or 0.0
            ratio = (oracle_p / liq) if (oracle_p > 0 and liq > 0) else 0.0
            hf0 = _hf_oc if 0.0 < _hf_oc else ratio
            if not (1.0 < hf0 <= hf_window):
                continue
            if _est_same_asset_profit(pos, coll_sym) < min_profit:
                continue
            seen.add(borrower)
            out.append((borrower, coll_sym, pos))
    return out


def predictive_arm_loop() -> None:
    """Entry point — daemon thread started from main.py (Phase 3)."""
    from cache.position_cache import record_onchain_hf as _rec_hf
    if not getattr(config, "PREDICTIVE_ARM_ENABLED", True):
        print("[PREDICTIVE_ARM] disabled (PREDICTIVE_ARM_ENABLED=false) — not arming")
        return
    print(
        f"[PREDICTIVE_ARM] loop started (every {getattr(config,'PREDICTIVE_ARM_LOOP_SEC',3.0)}s, "
        f"same-asset coll==debt ≥${getattr(config,'PREDICTIVE_ARM_MIN_PROFIT_USD',3.0):.0f} "
        f"→ project t_cross → arm crossing block)"
    )
    pool_addr = Web3.to_checksum_address(config.AAVE_POOL_ADDRESS)
    loop_sec = getattr(config, "PREDICTIVE_ARM_LOOP_SEC", 3.0)
    repoll_sec = getattr(config, "PREDICTIVE_RATE_REPOLL_SEC", 45.0)
    horizon = getattr(config, "PREDICTIVE_ARM_HORIZON_SEC", 600.0)
    imminent_sec = getattr(config, "PREDICTIVE_ARM_IMMINENT_SEC", 4.0)
    while True:
        time.sleep(loop_sec)
        try:
            now = time.time()
            cands = _arm_candidates(now)
            if not cands:
                continue

            # (1) Ensure fresh accrual rates for the involved assets (stale > repoll_sec).
            need_syms = []
            with _arm_rate_lock:
                for _, coll_sym, _ in cands:
                    _, _, ts = _arm_rate_cache.get(coll_sym, (0.0, 0.0, 0.0))
                    if now - ts > repoll_sec and coll_sym not in need_syms:
                        need_syms.append(coll_sym)
            if need_syms:
                try:
                    _fetch_reserve_rates(_get_arm_w3(), need_syms, now)
                except Exception:
                    _reset_arm_w3()
                    # No fresh rates → can't project this cycle; reactive levers still cover.
                    continue

            # (2) Authoritative HF0 for all candidates in one aggregate3 getUserAccountData
            #     (also seeds onchain_hf so the sweeper/seed-loop see the same ground truth).
            calls = [
                {
                    "target":       pool_addr,
                    "allowFailure": True,
                    "callData":     _GET_ACCOUNT_SELECTOR + _abi_encode(
                        ["address"], [Web3.to_checksum_address(b)]
                    ),
                }
                for b, _, _ in cands[:_SAME_ASSET_SEED_MAX]
            ]
            try:
                results = _aggregate3(_get_arm_w3(), calls)
                _mark_rpc_ok()
            except Exception:
                _reset_arm_w3()
                continue
            now2 = time.time()

            armed = 0
            for i, (success, data) in enumerate(results):
                if not success or not data:
                    continue
                borrower, coll_sym, pos = cands[i]
                try:
                    acc = _abi_decode(
                        ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"],
                        data,
                    )
                except Exception:
                    continue
                if acc[1] == 0:
                    continue  # repaid
                hf0 = acc[5] / 1e18
                _rec_hf(pos, hf0, now2)
                if hf0 <= 1.0:
                    # Already crossed — reactive sweeper path owns it; flag imminent so the
                    # seed loop polls it at the fast cadence right now.
                    _flag_predictive_imminent(borrower, now2)
                    try:
                        _add_sniper_target(borrower, ttl=15)
                    except Exception:
                        pass
                    _notify_update(coll_sym)
                    continue

                with _arm_rate_lock:
                    rate = _arm_rate_cache.get(coll_sym)
                if not rate:
                    continue
                s_per_sec, b_per_sec, _ = rate
                denom = b_per_sec - hf0 * s_per_sec
                if denom <= 0:
                    continue  # not decaying (supply growth dominates) — never crosses
                t_cross = (hf0 - 1.0) / denom
                if t_cross <= 0 or t_cross > horizon:
                    continue

                # (3) Front-load presign as soon as the cross is within the horizon — the
                #     signed TX is ready well ahead, so the crossing block doesn't eat ECDSA.
                _calldata = getattr(pos, "pre_calldata", None)
                if _calldata:
                    try:
                        from workers.decision_worker import _try_presign
                        _try_presign(borrower, _calldata, config.GAS_MULTIPLIER_ATTACK)
                    except Exception:
                        pass

                # (4) Arm the crossing block: within ~imminent_sec force the seed loop to its
                #     fast (~1-block) cadence so the monotonic sweeper fires on the first
                #     confirmed sub-1 (block B), broadcast via the plain multi-RPC race
                #     (no Kairos EL equivalent on Base — see workers/sniper_broadcast.py).
                if t_cross <= imminent_sec:
                    _flag_predictive_imminent(borrower, now2)
                    try:
                        _add_sniper_target(borrower, ttl=15)
                    except Exception:
                        pass
                    _notify_update(coll_sym)
                    armed += 1
                    _b_delta = int(round(t_cross / _base_time.step_at(now2)))
                    print(
                        f"[PREDICTIVE_ARM] ARM {borrower[:10]} {coll_sym}/{coll_sym} "
                        f"HF={hf0:.6f} t_cross={t_cross:.2f}s (~B+{_b_delta}) "
                        f"profit=${_est_same_asset_profit(pos, coll_sym):.2f} → seed-fast"
                    )
            if armed:
                print(f"[PREDICTIVE_ARM] cycle: {armed}/{len(cands)} armed near crossing")
        except Exception as exc:
            print(f"[PREDICTIVE_ARM] loop error: {exc}")


def attack_window_refresh_loop() -> None:
    """Entry point — daemon thread started from main.py."""
    def _host(u: str) -> str:
        return u.split("//")[1].split("/")[0] if u else "<none>"
    print(
        f"[ATTACK_REFRESH] worker started (event-driven, keep-alive "
        f"primary={_host(_PRIMARY_URL)} fallback={_host(_FALLBACK_URL)})"
    )

    global _sweep_current_future
    while True:
        # Block until price_worker/cex_price_worker fires notify_update(),
        # or until _FALLBACK_TIMEOUT seconds pass (quiet-market safety net).
        updated_assets = wait_for_attack_refresh(timeout=_FALLBACK_TIMEOUT)

        now = time.time()

        if updated_assets:
            # Asset-filtered path: only refresh positions for updated assets.
            # Per-asset cooldown stops Binance-tick storms (Binance fires every 10-30ms).
            ready = []
            expanded_assets = _expand_target_assets(updated_assets)
            with _cooldown_lock:
                for asset in set(expanded_assets):
                    if now - _last_refreshed.get(asset, 0.0) >= _ASSET_COOLDOWN_SEC:
                        _last_refreshed[asset] = now
                        ready.append(asset)
            if not ready:
                continue  # all assets refreshed within cooldown window — skip
            target = ready
        else:
            # Fallback: 60s elapsed with no price events — scan everything.
            target = None

        # Single-active-sweep guard: with fast-fail providers a sweep finishes in <1s
        # normally and ~8s worst case, so this rarely triggers; it prevents pile-up.
        if _sweep_current_future is not None and not _sweep_current_future.done():
            continue
        try:
            sweep_id = _next_sweep_id()
            _sweep_current_future = _sweep_executor.submit(_run_sweep, target, sweep_id)
            _sweep_current_future.result(timeout=_SWEEP_DEADLINE_SEC)
        except concurrent.futures.TimeoutError:
            print(f"[ATTACK_REFRESH] sweep exceeded {_SWEEP_DEADLINE_SEC:.0f}s — provider slow, resetting")
            _reset_primary()
        except Exception as exc:
            print(f"[ATTACK_REFRESH] loop error: {exc}")


# ── Stale-onchain_hf eviction (FIX-STALE-HF-EVICT, 2026-06-19) ──────────────────
# Root case: borrower 0x9c95…96CC. A watchlist entry whose cached collateral/debt
# amounts went stale AFTER the borrower DELEVERAGED (repaid $1712 → $33 debt) keeps
# producing a phantom synthetic HF in decision_worker:
#     hf = price / pos.liq_price            (decision_worker.py:596)
# With a 14h-stale liq_price (1720.61) and live WETH ~$1690 this gives hf ≈ 0.98 < 1.0,
# so notify_liquidation_found() sprays repeated "🚨 Возможность ликвидации" alerts even
# though the REAL on-chain HF is 6.88 (totally healthy). Each ≥2% synthetic-HF wiggle
# bypasses notifier's per-borrower cooldown (_BORROWER_HF_DROP=0.02) → message storm.
# No TX ever fires (the execution on-chain confirm aborts) → it is pure alert-noise.
#
# The main sweep only handled FULL repayment (total_debt==0) and, for this entry, was
# not re-seeding onchain_hf at all (onchain_hf_at stuck 14h). This dedicated daemon is
# the backstop: every near-liq-looking entry whose onchain_hf is older than
# _STALE_HF_EVICT_SEC is revalidated on-chain. If the borrower has deleveraged to a
# clearly-healthy HF (≥ _EVICT_HEALTHY_HF, well above every watchlist tier) or fully
# repaid → the stale entry is evicted from the watchlist + marked inactive in the DB.
# A genuinely near-liq position (on-chain HF still inside a watchlist tier) only gets
# its onchain_hf refreshed and a breakdown requeue — it STAYS tracked.
_STALE_HF_EVICT_SEC   = 1800.0   # onchain_hf older than 30 min on a near-liq entry → revalidate
_STALE_HF_NEARLIQ     = 1.0      # only act on entries that LOOK liquidatable (synthetic ratio < this)
_EVICT_HEALTHY_HF     = 1.50     # on-chain HF ≥ this (above coll=1.30 / debt=1.40 tiers) → evict
_STALE_HF_LOOP_SEC    = 60.0
_STALE_HF_MAX_CANDS   = 60       # cap per cycle (≤4 aggregate3 batches of 15)

# Dedicated read socket — must NOT share _w3_arm (predictive_arm_loop runs concurrently
# and interleaving two threads on one HTTPProvider socket corrupts responses).
_w3_evict: "Web3 | None" = None


def _get_evict_w3() -> "Web3":
    global _w3_evict
    if _w3_evict is None:
        _w3_evict = _make_w3(_PRIMARY_URL)
    return _w3_evict


def _reset_evict_w3() -> None:
    global _w3_evict
    _w3_evict = None


def _evict_deleveraged(borrower: str, coll_sym: str, debt_sym: str,
                       hf_chain: float, reason: str) -> None:
    """Remove a deleveraged/repaid borrower from BOTH watchlist indices + mark inactive."""
    print(
        f"[STALE_HF_EVICT] {borrower[:10]} {coll_sym}/{debt_sym} onchain_hf={hf_chain:.3f} "
        f"({reason}) → remove from watchlist + mark_inactive"
    )
    try:
        from cache.watchlist_cache import (
            remove_position as _rm,
            remove_borrower_from_all_debt_indices as _rm_debt,
        )
        _rm(coll_sym, borrower)
        _rm_debt(borrower)
    except Exception as _e:
        print(f"[STALE_HF_EVICT] remove_position failed: {_e}")
    try:
        from db.database import mark_borrower_inactive as _mark_inactive
        _mark_inactive(borrower)
    except Exception as _e:
        print(f"[STALE_HF_EVICT] mark_inactive failed: {_e}")


def _stale_hf_candidates(now: float) -> list[tuple]:
    """(borrower, coll_sym, pos) for near-liq watchlist entries with stale onchain_hf,
    oldest-onchain_hf first, capped at _STALE_HF_MAX_CANDS."""
    snap = watchlist_cache.snapshot()
    seen: set = set()
    out: list[tuple] = []
    for coll_sym, positions in snap.items():
        if not positions:
            continue
        oracle_p = get_oracle_price(coll_sym) or get_price(coll_sym) or 0.0
        if oracle_p <= 0:
            continue
        for borrower, pos in positions.items():
            if borrower in seen:
                continue
            liq = getattr(pos, "liq_price", 0.0) or 0.0
            if liq <= 0:
                continue  # liq_price=0 zombies handled by the _evict_zombie path
            if oracle_p / liq >= _STALE_HF_NEARLIQ:
                continue  # not near-liq by synthetic proxy → not spamming alerts
            if safe_age(getattr(pos, "onchain_hf_at", 0.0) or 0.0, now=now) < _STALE_HF_EVICT_SEC:
                continue  # onchain_hf fresh → trust the main sweep
            seen.add(borrower)
            out.append((borrower, coll_sym, pos))
    out.sort(key=lambda t: getattr(t[2], "onchain_hf_at", 0.0) or 0.0)  # oldest first
    return out[:_STALE_HF_MAX_CANDS]


def stale_hf_evict_loop() -> None:
    """Daemon (started from main.py): revalidate near-liq entries whose onchain_hf is
    stale, and evict borrowers that have deleveraged/repaid so partial repayments are
    accounted for (FIX-STALE-HF-EVICT)."""
    from cache.position_cache import record_onchain_hf as _rec_hf
    print(
        f"[STALE_HF_EVICT] loop started (every {_STALE_HF_LOOP_SEC:.0f}s; near-liq entries "
        f"onchain_hf>{_STALE_HF_EVICT_SEC:.0f}s → on-chain revalidate; "
        f"evict if HF≥{_EVICT_HEALTHY_HF} or repaid)"
    )
    pool_addr = Web3.to_checksum_address(config.AAVE_POOL_ADDRESS)
    while True:
        time.sleep(_STALE_HF_LOOP_SEC)
        try:
            now = time.time()
            cands = _stale_hf_candidates(now)
            if not cands:
                continue
            evicted = refreshed = 0
            for batch_start in range(0, len(cands), _BATCH_SIZE):
                batch = cands[batch_start : batch_start + _BATCH_SIZE]
                calls = [
                    {
                        "target":       pool_addr,
                        "allowFailure": True,
                        "callData":     _GET_ACCOUNT_SELECTOR + _abi_encode(
                            ["address"], [Web3.to_checksum_address(b)]
                        ),
                    }
                    for b, _, _ in batch
                ]
                try:
                    results = _aggregate3(_get_evict_w3(), calls)
                    _mark_rpc_ok()
                except Exception:
                    _reset_evict_w3()
                    continue  # transient RPC error — retry affected entries next cycle
                now2 = time.time()
                for i, (success, data) in enumerate(results):
                    if not success or not data:
                        continue
                    borrower, coll_sym, pos = batch[i]
                    try:
                        acc = _abi_decode(
                            ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"],
                            data,
                        )
                    except Exception:
                        continue
                    total_debt = acc[1] / 1e8
                    hf_chain   = acc[5] / 1e18
                    debt_sym   = getattr(pos, "debt_symbol", "") or ""
                    if total_debt == 0:
                        _evict_deleveraged(borrower, coll_sym, debt_sym, hf_chain, "repaid_full")
                        evicted += 1
                    elif hf_chain >= _EVICT_HEALTHY_HF:
                        _evict_deleveraged(borrower, coll_sym, debt_sym, hf_chain, "deleveraged")
                        evicted += 1
                    else:
                        # Genuinely near-liq (or only moderately healthy) → seed fresh
                        # onchain_hf and requeue breakdown to repair stale amounts/liq_price.
                        # Keeps the position tracked; the alert path now sees a fresh HF.
                        _rec_hf(pos, hf_chain, now2)
                        add_addresses([borrower], priority=PRIORITY_WARM)
                        refreshed += 1
            if evicted or refreshed:
                print(
                    f"[STALE_HF_EVICT] cycle: {evicted} evicted, {refreshed} revalidated "
                    f"(of {len(cands)} stale near-liq)"
                )
        except Exception as exc:
            print(f"[STALE_HF_EVICT] loop error: {exc}")
