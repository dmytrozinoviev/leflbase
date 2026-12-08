"""
Sniper Loop — hot path entry point.

Фаза 3 (2026-06-03): asyncio.run(hot_main()) — один OS-тред, нет GIL.

Pipeline:
  hot_main() →  asyncio.gather(
    price_feed_loop(),           # Chainlink WS + inline _scan_watchlist
    oracle_logs_loop(),          # async getLogs confirmation
    _broadcast_keepalive_aio(), # HTTP keepalive
    _scan_loop(),                # main candidate scan (await _try_execute_aio)
    _maintenance_loop(),         # GC, hourly maint, skip log
    _pre_event_loop(),           # PRE_EVENT fast lane
  )

Gate chain latency target: < 2ms (vs 222–409ms в Phase 0).
send p50 target: ~15ms (vs 343ms в Phase 0).
"""

import asyncio
import os
import gc
import time
import threading

from cache.price_cache import (
    wait_for_update_aio, register_hot_loop,
    get_price, get_oracle_price, is_oracle_pending, get_ws_lead_ms,
)
from cache.watchlist_cache import get_positions, get_positions_by_debt, snapshot as _watchlist_snapshot
from cache.liquidation_index import get_nearest
from cache.sniper_targets import get_targets as _get_sniper_targets
from cache.execution_state import (
    is_executing, is_contract_revert_blocked,
    evict_stale_claims, periodic_evict_revert_state,
)
from cache.aggression_state import get_profile as _get_aggr_profile
from cache import presigned_tx_cache as _presign_cache
from cache.sniper_stats import get_trigger_multiplier as _get_asset_trigger_mul, get_win_rate as _get_win_rate
from cache import log_throttle as _log_throttle
from core.kill_switch import KILL_EVENT
import core.kill_switch as _ks
from core.adapters import registry as _adapters  # A2: per-protocol trigger-gate dispatch
from services.receipt_collector import get_cooldowns as _get_cooldowns, get_asset_pool_exhausted as _get_asset_pool_exhausted
from services import hot_prep as _hot_prep
from analysis.hf_transition_detector import get_hf_velocity
from analysis.market_fragility_engine import get_state as _get_fragility
from analysis.debt_side_utils import compute_debt_hf, get_debt_trigger_price, is_correlated_debt_pair

import config
from config import (
    HF_EXECUTION_THRESHOLD,
    MIN_PROFIT_USD,
    MIN_DEBT_USD,
    SKIP_DEBT_USD,
    CONTRACT_ADDRESS,
    GAS_MULTIPLIER_ATTACK,
)

import cache.operator_pool as _op_pool

# B6 (Option B): Compound positions live in a FULLY ISOLATED watchlist (never the shared
# Aave watchlist), so the non-protocol-aware Aave WARM/COLD workers never touch them. The
# sniper iterates it here. Zero overhead while Compound is disabled (flag is False).
from cache import compound_watchlist as _compound_wl
_COMPOUND_ACTIVE = "compound" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])

# Phase C (Option B): Morpho positions likewise live in a FULLY ISOLATED watchlist. The sniper
# iterates it here under the _MORPHO_ACTIVE flag. Zero overhead while Morpho is disabled.
from cache import morpho_watchlist as _morpho_wl
# LOAN-LEG: индекс «актив → заёмщики» ведётся по ОБЕИМ ногам позиции
# (morpho_scan_worker._publish), поэтому отдельный долговой бакет заводить не нужно —
# нужную карту уже ведёт фидер. Record-кэш даёт снимок рынка для ratio-HF.
from cache import morpho_asset_index as _morpho_aidx
from cache import morpho_record_cache as _morpho_rec
from workers import morpho_armed as _armed_q
_MORPHO_ACTIVE = "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])
# F3: сколько кандидатов одного рынка проверять одновременно (был строго 1 за раз).
_MORPHO_PARALLEL = int(getattr(config, "MORPHO_PARALLEL_CANDIDATES", 8))
# BR18 (каскад 08.10): скользящее окно кандидатов и порядок «ликвидируемые по призу».
_MORPHO_SLIDING_WINDOW = bool(getattr(config, "MORPHO_SLIDING_WINDOW", True))
_MORPHO_RANK_BY_PRIZE = bool(getattr(config, "MORPHO_RANK_BY_PRIZE", True))
_MORPHO_MERGE_ASSETS = bool(getattr(config, "MORPHO_MERGE_ASSETS", True))
# LY (пролив 29.10 20:39–20:49): loop стоял до 9.4 с (SEQ_DIRECT ack p90 193 мс, было 19–38) — отбор
# кандидатов (долговая нога по всей книге: cbBTC 4 099, WETH 1 000+) шёл одним синхронным куском, а
# гейт кандидата без реального await не отпускал loop. On: отбор — в потоке (loop получает GIL каждые
# switchinterval), после каждого кандидата окна — asyncio.sleep(0). Логика отбора и гейта та же.
_LOOP_YIELD = bool(getattr(config, "LOOP_YIELD", True))
_MORPHO_LOAN_LEG_WAKE_HF = float(getattr(config, "MORPHO_LOAN_LEG_WAKE_HF", 1.005))

from workers.sniper_state import (
    MAX_TX_PER_TICK,
    MAX_CANDIDATES_PER_TICK,
    PRICE_DRIFT_MAX,
    SKIP_LOG_INTERVAL,
)
from workers.sniper_broadcast import (
    _pick_lane,
    _broadcast_keepalive_aio,   # async HTTP keepalive task
    _loop_lag_monitor_aio,      # BR17c: лаг hot loop
    init_broadcast_aio,         # Фаза 4: сессии + регистрация hot loop
    _BROADCAST_URLS,
    _wss_senders,
)
from workers.sniper_gates import (
    _skip,
    gate_skip_ctx as _gate_skip_ctx,
    _drain_skip_log,
    _corr_ratio_hf,
    _candidate_score,
    _sweeper_confirmed,
    _try_execute_aio,
    _try_execute_batch_aio,
    _gate_skip_drain_loop,
    sweep_gate_state_caches,
)
from workers.sniper_oracle import (
    _ONCHAIN_READ_URL,
    price_feed_loop,
    oracle_logs_loop,
    _run_pre_event_fast_lane,
)


# ── Module-level state ────────────────────────────────────────────────────────
_REVERSE_CORR_DEBT_SYMBOLS = frozenset({"wstETH", "weETH", "rETH", "tBTC"})

_OPERATOR_ACCOUNTS: list = []
try:
    from eth_account import Account as _OpAccount
    _OPERATOR_ACCOUNTS = [_OpAccount.from_key(_k) for _k in getattr(config, "OPERATOR_KEYS", []) if _k]
    if _OPERATOR_ACCOUNTS:
        print(f"[SNIPER] multi-EOA lanes: {len(_OPERATOR_ACCOUNTS)} extra operator(s) loaded "
              f"({', '.join(a.address[:10] for a in _OPERATOR_ACCOUNTS)})")
except Exception as _op_load_err:
    print(f"[SNIPER] multi-EOA lanes: operator load failed ({_op_load_err}) — single-EOA only")

_debt_no_liq_warned: set[str] = set()

# A3: per-protocol fire-lane selection. Replaces the global _pick_lane(_OPERATOR_ACCOUNTS)
# so each position fires from ITS protocol's dedicated wallets (independent nonce).
_lane_warned: set[str] = set()
_lane_reserve_log_ts = [0.0]


def _lane_reserve(pool: list) -> list:
    """BR15a: полосы без подписанных, ещё не ушедших выстрелов раунда (SVR_SHOT_LANE_RESERVE).

    Все полосы заняты — пул как есть (выстрел снайпера важнее, а атомарный откат SVR_SHOT
    уже не оставит под ним дыру). Флаг off — пул как есть, в журнал `would_avoid`.
    MW-FIX R2 (15.10): так же — полосы с подписанным выстрелом Moonwell (флаг MOONWELL_LANE_RESERVE)."""
    if not pool:
        return pool
    held_svr: set = set()
    held_mw: set = set()
    try:
        from workers.svr_shot import held_operator_addresses
        held_svr = held_operator_addresses()
    except Exception:
        pass
    try:
        from workers.moonwell_shot import held_operator_addresses as _mw_held
        held_mw = _mw_held()
    except Exception:
        pass
    held = held_svr | held_mw
    if not held:
        return pool
    if all(a.address.lower() not in held for a in pool):
        return pool
    avoid = (held_svr if getattr(config, "SVR_SHOT_LANE_RESERVE", False) else set()) | \
        (held_mw if getattr(config, "MOONWELL_LANE_RESERVE", False) else set())
    n_held = sum(a.address.lower() in held for a in pool)
    free = [a for a in pool if a.address.lower() not in avoid]
    on = len(free) < len(pool)
    now = time.time()
    if now - _lane_reserve_log_ts[0] >= 1.0:
        _lane_reserve_log_ts[0] = now
        print(f"[SNIPER] lane_reserve {'avoid' if on and free else 'would_avoid'} "
              f"held={n_held}/{len(pool)}{' mw=' + str(len(held_mw)) if held_mw else ''}"
              f"{' (все заняты — как было)' if not free else ''}")
    return free if on and free else pool


def _pick_protocol_lane(pos, fire_idx: int):
    """Pick the fire-lane wallet for THIS position's protocol (A3).

    Aave (has a shared-execution_state primary): fire_idx 0 → None (primary lane,
    signs with `account` on the shared execution_state nonce), >0 → round-robin over
    op_pool lanes (KEY1..4). Byte-identical to the legacy
    _pick_lane(_OPERATOR_ACCOUNTS, fire_idx).

    Other protocols (no shared primary): every lane is a DEDICATED op_pool wallet —
    never the Aave primary. (Full non-Aave firing also needs per-protocol contract_addr
    routing in _scan_loop — that lands in Phase B with Compound discovery.)"""
    ad = _adapters.get_adapter_for(pos)
    pool = [a for a in ad.pool_operators if _op_pool.is_registered(a)]
    if ad.primary_account is not None:
        return _pick_lane(pool, fire_idx)          # Aave: idx0 → primary, idx>0 → pool RR
    pool = _op_pool.fit_lanes(pool)               # BR4 (G1): пустые кошельки — мимо (LANE_BALANCE_FIT)
    pool = _lane_reserve(pool)                    # BR15a: мимо полос с ждущим выстрелом раунда
    if not pool:
        if ad.name not in _lane_warned:
            _lane_warned.add(ad.name)
            print(f"[SNIPER] ⚠ protocol '{ad.name}' has no registered op_pool wallets — skipping lane")
        return None
    return pool[fire_idx % len(pool)]


def _morpho_batch_lanes(batch: list, base_idx: int) -> list:
    """Кошельки для параллельной пачки Morpho-кандидатов [(borrower, pos, hf)] — B6.

    Флаг MORPHO_LANE_BY_BALANCE выключен: ровно `_pick_protocol_lane(pos, base_idx + i)`.
    Включён: кандидат с r-м по величине долгом получает кошелёк с r-м по величине
    балансом (со сдвигом base_idx, как в круговом выборе). Баланс — из кэша op_pool,
    который пишет почасовой heartbeat [OPERATORS]; неизвестный баланс = 0, при равных
    сохраняется порядок KEY_1..4. Пачка Morpho — один адаптер, пул берётся с первого.
    """
    if not batch:
        return []
    if not getattr(config, "MORPHO_LANE_BY_BALANCE", False):
        return [_pick_protocol_lane(pos, base_idx + i) for i, (_b, pos, _h) in enumerate(batch)]
    ad = _adapters.get_adapter_for(batch[0][1])
    pool = [a for a in ad.pool_operators if _op_pool.is_registered(a)]
    if ad.primary_account is not None or not pool:
        return [_pick_protocol_lane(pos, base_idx + i) for i, (_b, pos, _h) in enumerate(batch)]
    rich = sorted(_lane_reserve(_op_pool.fit_lanes(pool)),   # BR4 (G1) + BR15a
                  key=lambda a: -_op_pool.get_balance_wei(a.address))
    by_prize = sorted(range(len(batch)),
                      key=lambda i: -float(getattr(batch[i][1], "debt_amount", 0.0) or 0.0))
    lanes: list = [None] * len(batch)
    for rank, i in enumerate(by_prize):
        lanes[i] = rich[(base_idx + rank) % len(rich)]
    return lanes


def _firing_addresses() -> set[str]:
    """Адреса (lower), которые подписывают файры включённых протоколов (28.09).

    Алерт «Operator ETH LOW» — про кошельки, у которых файр упадёт по insufficient funds.
    Owner (`PRIVATE_KEY`) входит только в набор Aave (выключен 12.08); в Morpho он лишь
    админ и получатель прибыли (B6) — его баланс печатается в [OPERATORS], но не алертится.
    Пустое множество = реестр ещё не собран → вызывающий алертит по всем, как раньше.
    """
    out: set[str] = set()
    try:
        for ad in _adapters.enabled_adapters():
            out.update(a.address.lower() for a in (ad.operators or []))
    except Exception:
        return set()
    return out


def _rank_morpho_candidates(positions: dict, price: float) -> list:
    """[(borrower, pos, hf_proxy)] в порядке срочности — F3.

    Тот же принцип, что FIX-4.3 (C8) для Aave: сортировка не «по HF по возрастанию», а по
    удалённости от границы, с отправкой глубоко подводных зомби В ХВОСТ. При параллельном
    обходе кап (effective_max_tx) съедается ПЕРВЫМИ проверенными, и если первыми идут
    зомби с hf_proxy≈0 (прибыли там нет ни при какой цене), кандидаты у самой границы —
    те, за которые и идёт гонка — до гейта не доходят."""
    out: list = []
    for borrower, pos in positions.items():
        if pos.liq_price <= 0:
            continue
        hf = price / pos.liq_price
        out.append((borrower, pos, hf))
    out.sort(key=_morpho_urgency_key)
    return out


def _morpho_urgency_key(cand: tuple):
    """zombies (hf < 0.97) — в хвост, остальные по близости к 0.999.

    BR18b (каскад 08.10, wake p50 170 / p90 478 / max 1029 мс): по |hf − 0.999| здоровая
    позиция с hf 1.0005 шла РАНЬШЕ ликвидируемой с hf 0.995, а размер приза не учитывался
    вовсе — первые слоты каскада съедали confirm'ы здоровых. Под MORPHO_RANK_BY_PRIZE:
    сначала ликвидируемые по прокси (hf < 1) по убыванию долга, затем остальные по близости
    к границе, зомби — в хвост, как было."""
    hf = cand[2]
    if _MORPHO_RANK_BY_PRIZE:
        if hf < 0.97:
            return (2, abs(hf - 0.999))
        if hf < 1.0:
            return (0, -float(getattr(cand[1], "debt_amount", 0.0) or 0.0))
        return (1, abs(hf - 0.999))
    return (hf < 0.97, abs(hf - 0.999))


def _morpho_merged_candidates(assets: list, price_fn) -> list:
    """BR18c: [(asset, price, (borrower, pos, hf))] по всем активам тика — общий ранг
    (_morpho_urgency_key), заёмщик один раз (первое вхождение = лучший ранг)."""
    merged: list = []
    for a in assets:
        pa = price_fn(a)
        if not pa or pa <= 0:
            continue
        ca = _morpho_candidates_for_asset(a, pa)
        nl = _morpho_loan_leg_count(a, ca)
        if nl:
            print(f"[SNIPER] morpho {a} candidates={len(ca)} loan_leg={nl}")
        merged.extend((a, pa, c) for c in ca)
    merged.sort(key=lambda x: _morpho_urgency_key(x[2]))
    seen: set = set()
    out: list = []
    for x in merged:
        if x[2][0] in seen:
            continue
        seen.add(x[2][0])
        out.append(x)
    return out


async def _morpho_dispatch(n: int, run_one, max_fire: int, parallel: int,
                           on_error=None) -> int:
    """BR18a: скользящее окно на `parallel` слотов вместо пачек с барьером.

    Было: пачка из 8 → asyncio.gather → следующая пачка. Каждая пачка ждала САМОГО
    медленного (confirm 300–1100 мс), и кандидат из 3-й пачки получал wake ~1 с
    (08.10 16:02:34: 472–1029 мс). Теперь `parallel` воркеров берут следующий индекс,
    как только освободились; порядок взятия — порядок списка. Кап `max_fire` проверяется
    перед каждым взятием (как раньше — перед пачкой). → число выстрелов."""
    fired = [0]
    it = iter(range(n))

    async def _worker():
        for i in it:                       # общий итератор: next() синхронен в одном loop
            if fired[0] >= max_fire:
                return
            await _hot_prep.yield_if_hot()   # HY (28.10): подпись по transmit — loop отпускает GIL
            if _LOOP_YIELD:
                await asyncio.sleep(0)       # LY: гейт без реального await не отпускал loop
            try:
                r = await run_one(i)
            except Exception as e:
                if on_error:
                    on_error(i, e)
                continue
            if r is True:
                fired[0] += 1

    await asyncio.gather(*(_worker() for _ in range(max(1, min(parallel, n)))))
    return fired[0]


def _morpho_loan_leg_candidates(asset: str, exclude: set) -> list:
    """[(borrower, pos, hf)] для позиций, которым этот тик двигает ДОЛГОВУЮ ногу.

    Почему это отдельная ветка, а не тот же `price / liq_price`: `liq_price` — это USD-цена
    КОЛЛАТЕРАЛЯ при HF=1, посчитанная при фиксированной цене займа. Для тика по займу она
    отвечает не на тот вопрос, и делить цену WETH на порог по cbBTC просто бессмысленно.
    HF долговой ноги берётся той же ratio-формулой, которой судит гейт
    (`compute_live_hf_morpho` + preconf-aware `_engine_price_fn`, morpho_gate.py), так что
    ранжирование здесь и решение там считаются ОДНИМ И ТЕМ ЖЕ числом.

    Фильтр `MORPHO_LOAN_LEG_WAKE_HF` — см. коммент у константы в config.py.
    Fail-closed: нет записи или не считается HF → кандидат не поднимается (ровно как гейт,
    который на `hf_oracle is None` не стреляет)."""
    from workers.morpho_gate import _engine_price_fn
    from services.morpho_positions_fetcher import compute_live_hf_morpho

    out: list = []
    for borrower in _morpho_aidx.borrowers_for(asset):
        if borrower in exclude:
            continue
        coll = _morpho_aidx.coll_of(borrower)
        # coll == asset → это коллатеральная нога, её уже разобрал _rank_morpho_candidates
        # (а если там её не оказалось — значит liq_price невалиден, и тянуть её сюда нельзя).
        if not coll or coll == asset:
            continue
        pos = _morpho_wl.get_borrower_position(coll, borrower)
        if pos is None:
            continue
        record = _morpho_rec.get(borrower)
        if record is None:
            continue
        try:
            hf = compute_live_hf_morpho(record, _engine_price_fn)
        except Exception:
            continue
        if hf is None or hf >= _MORPHO_LOAN_LEG_WAKE_HF:
            continue
        out.append((borrower, pos, hf))
    return out


def _lv_note_pass() -> None:
    try:
        from services import sniper_liveness as _lv
        _lv.note_pass()
    except Exception:
        pass


def _morpho_candidates_for_asset(asset: str, price: float) -> list:
    """Все кандидаты Morpho, которых двигает тик по `asset` — по ОБЕИМ ногам, в порядке
    срочности.

    Коллатеральная ветка не тронута (тот же прокси и тот же порядок, что были), долговая
    добавлена сверху и пересортирована общим ключом срочности.

    Ложного файра это дать не может: гейт (`try_execute_morpho`) не верит переданному `hf`
    вообще — он пересчитывает HF сам и подтверждает его ончейн. `hf` здесь влияет только на
    очередь и на лог."""
    _lv_note_pass()                     # LV: снайпер отбирает кандидатов — жив
    cands = _rank_morpho_candidates(_morpho_wl.get_positions(asset), price)
    loan_leg = _morpho_loan_leg_candidates(asset, {b for b, _, _ in cands})
    if not loan_leg:
        return cands
    cands.extend(loan_leg)
    cands.sort(key=_morpho_urgency_key)
    return cands


def _morpho_loan_leg_count(asset: str, cands: list) -> int:
    """Сколько кандидатов в списке поднято долговой ногой — только для лога."""
    return sum(1 for _, pos, _ in cands
               if getattr(pos, "collateral_symbol", "") != asset)


def _operator_balance_urls() -> list[str]:
    """BR2b: узлы чтения балансов операторов (OPERATORS_BALANCE_POOL). Пусто = замеренные
    живые `latest`-узлы BR2a-2 (§5.4b) + warm; карантин и дубли отброшены."""
    raw = (getattr(config, "OPERATORS_BALANCE_URLS", "") or "").strip()
    seq = ([u.strip() for u in raw.split(",")] if raw else
           [getattr(config, "RPC_PUBLICNODE", ""), getattr(config, "RPC_BLASTAPI", ""),
            getattr(config, "RPC_DRPC", ""), getattr(config, "RPC_TENDERLY", ""),
            getattr(config, "RPC_WARM", "")])
    out: list[str] = []
    for u in seq:
        if u and u.startswith("http") and u not in out and not config._is_dead_rpc(u):
            out.append(u)
    return out


_op_bal_w3: dict = {}


def _read_operator_balances(addrs: list[str], urls: list[str]) -> tuple[dict, dict]:
    """BR2b (F1): баланс каждого кошелька — отдельно, с ротацией по узлам.

    Возврат: ({addr: wei}, {addr: [хосты отказов]}). Отказ одного кошелька/узла не роняет
    остальные (раньше один 403 Chainstack обнулял проверку всех на 4 суток). Кошелёк, который
    не прочитал ни один узел, в первом словаре отсутствует — вызывающий не трогает его кэш."""
    from services.web3_factory import make_w3
    from services.url_mask import host_of
    got: dict = {}
    failed: dict = {}
    for addr in addrs:
        for u in urls:
            w3 = _op_bal_w3.get(u)
            if w3 is None:
                w3 = _op_bal_w3[u] = make_w3(u, timeout=2.0)
            try:
                got[addr] = int(w3.eth.get_balance(addr))
                break
            except Exception:
                failed.setdefault(addr, []).append(host_of(u))
        if addr in got:
            failed.pop(addr, None)
    return got, failed


def _nonce_sync_once() -> str:
    """BR4 (F2/H2): nonce каждой зарегистрированной полосы против `pending` цепи (максимум
    по 2 узлам receipt-цепочки). Строка `[NONCE_SYNC]` печатается в ОБОИХ состояниях
    NONCE_SAFE_RESYNC; чинит расхождение только флаг: цепь впереди → вверх сразу (ручная tx,
    F2); цепь позади → вниз, только если полоса не выдавала nonce NONCE_SYNC_IDLE_SEC
    (выданный и потерянный nonce — дыра, за которой встанут все следующие выстрелы)."""
    from services.receipt_collector import chain_pending_nonce
    safe = bool(getattr(config, "NONCE_SAFE_RESYNC", False))
    idle_sec = float(getattr(config, "NONCE_SYNC_IDLE_SEC", 180.0))
    parts: list[str] = []
    bad = 0
    for acc in _op_pool.list_operators():
        addr = acc.address
        cur = _op_pool.get_nonce_for_address(addr)
        chain = chain_pending_nonce(addr)
        if cur is None or chain is None:
            parts.append(f"{addr[:10]} local={cur} chain=?")
            continue
        if chain == cur:
            stale = _op_pool.purge_free_below_by_address(addr, chain) if safe else []
            parts.append(f"{addr[:10]} {cur} ok" + (f" free−{stale}" if stale else ""))
            continue
        bad += 1
        idle = time.time() - _op_pool.last_alloc_ts_for_address(addr) >= idle_sec
        act = ""
        if safe:
            act, _before, _free = _op_pool.sync_chain_by_address(addr, chain, idle_sec)
        tag = {"up": "→↑", "down": "→↓"}.get(act, "" if chain > cur or idle else " (busy)")
        parts.append(f"{addr[:10]} local={cur} chain={chain} MISMATCH{tag}")
    line = (f"[NONCE_SYNC] {' | '.join(parts) or 'no lanes'} | mismatch={bad} "
            f"flag={'on' if safe else 'off'}")
    print(line)
    return line


# ── Phase 3: async coroutines ─────────────────────────────────────────────────

async def _maintenance_loop(account, contract_addr: str) -> None:
    """Periodic maintenance: GC, hourly balance/presign sweep, claim evict, skip log.

    Заменяет inline maintenance из sync sniper_loop main body.
    Периодически запускается в hot_main event loop.
    """
    from web3 import Web3
    _w3_maint = Web3(Web3.HTTPProvider(_ONCHAIN_READ_URL, request_kwargs={"timeout": 2.0}))
    _kill = _ks.KillSwitch()

    _last_gc      = time.time()
    _last_skip    = time.time()
    _last_evict   = time.time()
    _last_kill_chk = time.time()
    _last_gas     = time.time()
    _HOURLY_MAINT_INTERVAL = 3600.0
    # G5: первый прогон — через 20 с после старта, а не через час. Балансы операторов
    # теперь не только алерт, но и вход горячего пути (clamp ставки под подписуемую);
    # пустой кэш весь первый час означал бы час работы по старому поведению —
    # ровно тот отказ `insufficient funds`, который и чиним.
    _last_hourly  = time.time() - _HOURLY_MAINT_INTERVAL + 20.0
    _CLAIM_EVICT_INTERVAL  = 30.0
    _CLAIM_MAX_AGE_SEC     = 90.0
    _KILL_CHECK_INTERVAL   = 10.0
    # FIX-1.8: 15→5s — на спайке base fee 15s-старый кэш давал gasPrice ниже
    # block base fee (23 отказа sequencer 14:04–14:06 на проливе 06-05).
    _GAS_UPDATE_INTERVAL   = 5.0

    # BR4 (F2): сверка nonce полос с цепью — первый прогон через 60 с после старта.
    _NONCE_SYNC_SEC = float(getattr(config, "NONCE_SYNC_SEC", 300.0))
    _last_nonce_sync = time.time() - _NONCE_SYNC_SEC + 60.0
    # BR3 (F4): строка вердиктов confirm — раз в 60 с, при любых флагах (метрика в обоих состояниях).
    _last_cv_line = time.time()

    while not KILL_EVENT.is_set():
        await asyncio.sleep(5.0)
        now = time.time()

        if now - _last_cv_line >= 60.0:
            _last_cv_line = now
            try:
                from services import confirm_verdict as _cvl
                _cv_line = _cvl.drain_line()
                if _cv_line:
                    print(_cv_line)
            except Exception as _cv_err:
                print(f"[CONFIRM_VERDICT] error: {_cv_err}")
            # BR8 (F8): модель Morpho по фидам оракула рынка — тень в обоих состояниях флага.
            try:
                from services.morpho_positions_fetcher import basis_drain_line as _bdl
                _b_line = _bdl()
                if _b_line:
                    print(_b_line)
            except Exception as _b_err:
                print(f"[MORPHO_HF_BASIS] error: {_b_err}")
            # BR12 (F13): якорь HF в окне transmit→apply SVR — тень в обоих состояниях флага.
            try:
                from services.morpho_positions_fetcher import anchor_drain_line as _adl
                _a_line = _adl()
                if _a_line:
                    print(_a_line)
            except Exception as _a_err:
                print(f"[MORPHO_ANCHOR] error: {_a_err}")

        if _NONCE_SYNC_SEC > 0 and now - _last_nonce_sync >= _NONCE_SYNC_SEC:
            _last_nonce_sync = now
            try:
                await asyncio.to_thread(_nonce_sync_once)
            except Exception as _ns_err:
                from services.url_mask import mask_urls as _mask_ns
                print(f"[NONCE_SYNC] error: {_mask_ns(_ns_err)}")

        if now - _last_kill_chk >= _KILL_CHECK_INTERVAL:
            _last_kill_chk = now
            try:
                # Этап 0.2: check() читает sqlite (reverts/daily_loss/PGR) —
                # в executor-тред, не блокируем event loop.
                await asyncio.to_thread(_kill.check)
            except Exception:
                pass

        if now - _last_gas > _GAS_UPDATE_INTERVAL:
            _last_gas = now
            try:
                _blk = await asyncio.to_thread(_w3_maint.eth.get_block, 'latest')
                _bf_wei = getattr(_blk, 'baseFeePerGas', 0) or await asyncio.to_thread(_w3_maint.eth.gas_price)
                _gp_wei = max(int(_bf_wei * 1.15), int(config.BASE_MIN_GAS_PRICE_WEI * 1.1))
                _gp_gwei = _gp_wei / 1e9
                from cache.gas_cache import (update_gas_price as _upd_gas,
                                             update_base_fee_wei as _upd_base_fee)
                _upd_gas(_gp_gwei)
                _upd_base_fee(_bf_wei)   # RAW baseFee для type-2 ставки (fixplan C1)
            except Exception:
                pass

        if now - _last_evict > _CLAIM_EVICT_INTERVAL:
            _last_evict = now
            try:
                _evicted = evict_stale_claims(_CLAIM_MAX_AGE_SEC)
                if _evicted:
                    print(f"[SNIPER] claim_watchdog evicted {len(_evicted)} stale claim(s)")
            except Exception:
                pass

        if now - _last_hourly > _HOURLY_MAINT_INTERVAL:
            _last_hourly = now
            try:
                periodic_evict_revert_state()
            except Exception:
                pass
            try:
                _ps_removed = _presign_cache.evict_stale()
                if _ps_removed:
                    print(f"[SNIPER] presign_sweep evicted {_ps_removed} stale presigned borrower(s)")
            except Exception:
                pass
            # FIX-1.7 (2026-06-10, аудит пролива): hourly ETH balance check всех
            # операторов. 06-05 оператор 0x8cB24baB остался без ETH в 19:00 и
            # простоял пустым ~10 часов (16 fail в горячую ночь, потеряны fires
            # до $2,770) — никто не заметил, т.к. проверки не было.
            try:
                _low_thr = getattr(config, "OPERATOR_LOW_ETH", 0.0005)
                _op_accounts = [account]
                try:
                    from cache.operator_pool import list_operators as _list_ops
                    _op_accounts.extend(_list_ops())
                except Exception:
                    pass
                # P0-3 (2026-08-21): порога «кошелёк пуст» мало. Под type-2 нода резервирует
                # gasLimit × maxFeePerGas, поэтому баланс = ПОТОЛОК подписуемой прибыли:
                # 0.0004 ETH → ~$6, то есть дорогие шансы отклоняются гарантированно, а
                # алерт при этом молчит (0.0004 > OPERATOR_LOW_ETH=0.0002). Считаем и
                # второй, содержательный порог — сколько прибыли кошелёк вообще потянет.
                _tgt_profit = float(getattr(config, "OPERATOR_TARGET_PROFIT_USD", 200.0))
                _gas_limit = int(getattr(config, "MORPHO_GAS_LIMIT", 0)
                                 if "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", [])
                                 else getattr(config, "GAS_LIMIT_LIQUIDATION", 0)) or 1_400_000
                _low_ops: list[str] = []
                _weak_ops: list[str] = []
                _bal_parts: list[str] = []
                _seen_addrs: set[str] = set()
                _firing = _firing_addresses()
                # BR2b (F1): под OPERATORS_BALANCE_POOL — все кошельки заранее, каждый
                # отдельно с ротацией узлов; непрочитанный пропускается, остальные идут.
                _pool_bal = bool(getattr(config, "OPERATORS_BALANCE_POOL", False))
                _bal_got: dict = {}
                _bal_failed: dict = {}
                if _pool_bal:
                    _uniq = list(dict.fromkeys(
                        a for a in (getattr(o, "address", None) for o in _op_accounts) if a))
                    _bal_got, _bal_failed = await asyncio.to_thread(
                        _read_operator_balances, _uniq, _operator_balance_urls())
                for _op_acc in _op_accounts:
                    _addr = getattr(_op_acc, "address", None)
                    if not _addr or _addr in _seen_addrs:
                        continue
                    _seen_addrs.add(_addr)
                    if _pool_bal:
                        if _addr not in _bal_got:
                            _bal_parts.append(f"{_addr[:10]}=?")
                            continue
                        _ob_wei = _bal_got[_addr]
                    else:
                        _ob_wei = await asyncio.to_thread(_w3_maint.eth.get_balance, _addr)
                    _ob_eth = _ob_wei / 1e18
                    # G5 (пролив 2026-09-02): тот же прочитанный баланс кладём в кэш,
                    # чтобы горячий путь мог УРЕЗАТЬ ставку до подписуемой вместо отказа
                    # `insufficient funds` (tx на $29.68 02.09 не ушла вообще).
                    # Лишних RPC не добавляет — читаем ровно то, что уже читали.
                    try:
                        _op_pool.set_balance_wei(_addr, _ob_wei)
                    except Exception:
                        pass
                    try:
                        from cache.gas_cache import max_signable_profit_usd as _max_prof
                        _ceil = _max_prof(_ob_wei, _gas_limit)
                        # B6: в честной гонке (H2-3) кап снят — потолок снова конечный.
                        _ceil_race = _max_prof(_ob_wei, _gas_limit, race=True)
                    except Exception:
                        _ceil = _ceil_race = -1.0
                    # G5: inf = ставка упёрлась в GAS_TIP_SOFT_CAP_WEI, а не в баланс —
                    # этот кошелёк подписывает любой приз (см. max_signable_profit_usd).
                    def _fmt_ceil(c: float) -> str:
                        return "$∞" if c == float("inf") else f"${c:.0f}"
                    if _ceil >= 0:
                        _ceil_tag = f"(≤{_fmt_ceil(_ceil)}"
                        if _ceil_race >= 0:
                            _ceil_tag += f" | race≤{_fmt_ceil(_ceil_race)}"
                        _ceil_tag += ")"
                    else:
                        _ceil_tag = ""
                    _bal_parts.append(f"{_addr[:10]}={_ob_eth:.4f}{_ceil_tag}")
                    if _firing and _addr.lower() not in _firing:
                        continue  # не стреляет (owner при выключенном Aave) — только в лог
                    if _ob_eth < _low_thr:
                        _low_ops.append(f"{_addr} ({_ob_eth:.5f} ETH)")
                    elif 0.0 <= _ceil < _tgt_profit:
                        _weak_ops.append(f"{_addr} ({_ob_eth:.5f} ETH → подписывает "
                                         f"≤ ${_ceil:.2f} прибыли)")
                print(f"[OPERATORS] ETH balances: {' '.join(_bal_parts)} "
                      f"| signable-profit target ${_tgt_profit:.0f} @ gas_limit {_gas_limit}")
                if _bal_failed:
                    print(f"[OPERATORS] balance check partial: "
                          f"{len(_bal_got)}/{len(_bal_got) + len(_bal_failed)} read; failed "
                          + " ".join(f"{a[:10]}({','.join(h)})" for a, h in _bal_failed.items()))
                if _low_ops and bool(getattr(config, "OPERATOR_LOW_TG", True)):   # TWO (20.11): пуст. полосы выкл. путей
                    try:
                        from tg import notifier as _tg_op
                        _tg_op.send_direct(
                            "⛽️ <b>Operator ETH LOW</b> (порог "
                            f"{_low_thr} ETH) — fires будут падать insufficient funds:\n"
                            + "\n".join(f"<code>{_o}</code>" for _o in _low_ops)
                        )
                    except Exception:
                        pass
                # 2026-08-23: уведомление "Operator газ-потолок" отключено по просьбе
                # юзера (шумит) — код оставлен, не удалён.
                # if _weak_ops:
                #     try:
                #         from tg import notifier as _tg_op2
                #         _tg_op2.send_direct(
                #             f"⛽️ <b>Operator газ-потолок</b> — под EIP-1559 нода резервирует "
                #             f"gas_limit × maxFeePerGas, поэтому баланс ограничивает прибыль, "
                #             f"которую можно ПОДПИСАТЬ (таргет ${_tgt_profit:.0f}):\n"
                #             + "\n".join(f"<code>{_o}</code>" for _o in _weak_ops)
                #         )
                #     except Exception:
                #         pass
            except Exception as _ob_err:
                from services.url_mask import mask_urls as _mask_ob   # BR2b (F10): ключ в пути URL
                print(f"[OPERATORS] balance check error: {_mask_ob(_ob_err)}")

        if now - _last_gc > 60.0:
            gc.collect(0)
            sweep_gate_state_caches(now)
            _last_gc = now

        if now - _last_skip > SKIP_LOG_INTERVAL:
            _drain_skip_log()
            _last_skip = now


async def _morpho_armed_loop(account, contract_addr: str) -> None:
    """F2 (пролив 30/31.08) — перепроверка взведённых кандидатов.

    Кандидат попадает сюда, когда ЕДИНСТВЕННОЙ причиной отказа был ещё не приземлившийся
    transmit оракула: модель уже видит HF<порога, а ончейн-состояние — нет. До этого фикса
    такой кандидат выбрасывался навсегда (`return False` в morpho_gate), потому что триггер
    был ценовым событием, оно отработало, а нового пробуждения по той же цене не будет.
    За ночь 30/31.08 так ушло 49 позиций на $4 903.

    Каденция — `MORPHO_ARMED_RECHECK_MS` (400 мс = 2 флешблока Base), горизонт —
    `MORPHO_ARMED_TTL_SEC` (6 с ≈ 3 блока). Позиция берётся СВЕЖАЯ из вотчлиста: за эти
    секунды refresh-воркер мог обновить liq_price/onchain_hf."""
    if not (_MORPHO_ACTIVE and _armed_q.enabled()):
        return
    interval = max(0.05, float(getattr(config, "MORPHO_ARMED_RECHECK_MS", 400.0)) / 1000.0)
    print(f"[MORPHO_ARMED] recheck loop started — every {interval * 1000:.0f}ms, "
          f"ttl {getattr(config, 'MORPHO_ARMED_TTL_SEC', 6.0)}s")
    while not KILL_EVENT.is_set():
        try:
            await asyncio.sleep(interval)
            if time.time() < _ks.EXEC_PAUSED_UNTIL:
                continue
            entries = _armed_q.due()
            if not entries:
                continue
            aggr = _get_aggr_profile()
            _min_profit = aggr.min_profit or MIN_PROFIT_USD
            _drift_max  = aggr.drift_max or PRICE_DRIFT_MAX
            _idx = 0
            _coros = []
            for borrower, entry in entries:
                asset = entry["asset"]
                pos = _morpho_wl.get_borrower_position(asset, borrower) or entry["pos"]
                if pos is None or pos.liq_price <= 0:
                    _armed_q.disarm(borrower)
                    continue
                price = get_price(asset)
                if not price or price <= 0:
                    continue
                _coros.append((borrower, _adapters.get_adapter_for(pos).try_execute(
                    borrower, pos, asset, pos.debt_symbol, price, price / pos.liq_price,
                    time.time(), account, contract_addr, _min_profit, _drift_max,
                    operator=_pick_protocol_lane(pos, _idx),
                    from_armed=True,
                )))
                _idx += 1
            if not _coros:
                continue
            for (borrower, _), _r in zip(_coros, await asyncio.gather(
                    *(c for _, c in _coros), return_exceptions=True)):
                if _r is True:
                    _armed_q.disarm(borrower, fired=True)
                    print(f"[MORPHO_ARMED] fired from armed queue {borrower[:10]}…")
                elif isinstance(_r, BaseException):
                    print(f"[MORPHO_ARMED] recheck error {borrower[:10]}: {_r}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[MORPHO_ARMED] loop error: {e}")


async def _scan_loop(account, contract_addr: str) -> None:
    """Phase 3 async main candidate scan — await _try_execute_aio() между awaits.

    wait_for_update_aio() — нативный asyncio.Event (Этап 0.3): писатели из любых
    тредов будят loop через call_soon_threadsafe, to_thread-хоп убран.
    Всё остальное (scoring, trigger check, debt-side) — sync, быстрое.
    Gate chain (await _try_execute_aio) — атомарна в event loop, нет GIL.
    """
    _tick_operators_cache: list = []
    _tick_fire_idx_total: int = 0

    while not KILL_EVENT.is_set():
        try:
            # Non-blocking wait: event loop обрабатывает keepalive/oracle пока ждём
            updated_assets = await wait_for_update_aio(2.0)

            if KILL_EVENT.is_set():
                break
            if time.time() < _ks.EXEC_PAUSED_UNTIL:
                continue
            if not updated_assets:
                continue

            t_wake = time.time()
            # G3 (пролив 2026-09-02, находка №7): `t_wake` ставился ЗДЕСЬ — один раз на
            # весь тик, до обхода unique_assets — и дальше уезжал в broadcast как
            # t_price_event = t_hf_detected = t_decision_done. Поэтому «queue=2625ms»
            # включало обход ЧУЖИХ активов, а «hf=0.0ms decision=0.0ms» означало «не
            # измеряется». Тиковую метку оставляем (по ней считается бюджет тика), но
            # каждому активу ниже ставится СВОЯ (t_wake_asset).

            # FIX-5.3 (аудит пролива): прежний one-liner (`seen.add(a) or a in seen - {a}`)
            # был no-op — `a in seen - {a}` всегда False, дубликаты не выкидывались.
            unique_assets = list(dict.fromkeys(updated_assets))

            aggr = _get_aggr_profile()
            effective_min_profit    = aggr.min_profit or MIN_PROFIT_USD
            effective_drift_max     = aggr.drift_max  or PRICE_DRIFT_MAX
            effective_max_tx        = aggr.max_tx_per_tick or MAX_TX_PER_TICK
            effective_max_candidates = getattr(aggr, "max_candidates_per_tick", 0) or MAX_CANDIDATES_PER_TICK
            aggr_trigger_mul        = aggr.trigger_buffer_mul

            _tick_fire_idx  = 0  # A3: lanes now resolved per-protocol via _pick_protocol_lane(pos, idx)

            # ── BR18c: Morpho по ВСЕМ активам тика — один ранжированный список, одно окно ──
            # Было: актив за активом; кандидаты cbADA ждали, пока закончатся все кандидаты
            # cbXRP (и эта очередь пряталась в стадии `feed`, а не `wake`). Теперь свободный
            # слот берёт следующую по призу позицию любого актива; кап — по активу, как был;
            # заёмщик, поднятый двумя активами (две ноги), идёт один раз — первым по рангу.
            _fired_by_asset: dict = {}
            _morpho_merged = bool(_MORPHO_ACTIVE and _MORPHO_SLIDING_WINDOW and _MORPHO_MERGE_ASSETS)
            if _morpho_merged:
                await _hot_prep.yield_if_hot()   # HY: отбор синхронный (5124 cbBTC) — не в окне подписи
                _merged = (await asyncio.to_thread(_morpho_merged_candidates, unique_assets, get_price)
                           if _LOOP_YIELD else _morpho_merged_candidates(unique_assets, get_price))
                if _merged:
                    _mlanes_all = _morpho_batch_lanes([_x[2] for _x in _merged], _tick_fire_idx)

                    async def _run_merged(_i, _m=_merged, _l=_mlanes_all, _tw=t_wake,
                                          _mp=effective_min_profit, _md=effective_drift_max,
                                          _cap=effective_max_tx, _fb=_fired_by_asset):
                        _a, _pa, (_mb, _mpos, _mhf) = _m[_i]
                        if _fb.get(_a, 0) >= _cap:
                            return False
                        _r = await _adapters.get_adapter_for(_mpos).try_execute(
                            _mb, _mpos, getattr(_mpos, "collateral_symbol", "") or _a,
                            _mpos.debt_symbol, _pa, _mhf,
                            _tw, account, contract_addr, _mp, _md, operator=_l[_i],
                        )
                        if _r is True:
                            _fb[_a] = _fb.get(_a, 0) + 1
                        return _r

                    _nf = await _morpho_dispatch(
                        len(_merged), _run_merged, effective_max_tx * len(unique_assets),
                        _MORPHO_PARALLEL,
                        on_error=lambda _i, _e, _m=_merged:
                            print(f"[SNIPER] morpho candidate error {_m[_i][0]}: {_e}"))
                    _tick_fire_idx += _nf

            for asset in unique_assets:
                price = get_price(asset)
                if not price or price <= 0:
                    continue

                # G3: собственная метка пробуждения ЭТОГО актива. Всё, что ниже,
                # получает её вместо тиковой — иначе очередь по чужим активам
                # засчитывалась кандидату как его собственная задержка.
                t_wake_asset = time.time()
                fired_this_asset = _fired_by_asset.get(asset, 0)   # BR18c: выстрелы общего окна

                # ── MORPHO (isolated watchlist, Option B / plan §Invariant #3) ─────
                # Morpho positions live in their OWN watchlist (cache.morpho_watchlist),
                # never the shared Aave one. Iterate it for this asset and dispatch via the
                # protocol-aware adapter → MorphoAdapter.try_execute (per-market oracle gate).
                # The proxy HF (price/liq_price) is only the wake heuristic; the gate re-prices
                # off the market's own oracle and re-confirms on-chain (HF<1) before firing.
                # Fully skipped when Morpho is disabled.
                #
                # D4 (2026-08-14): стоит ВЫШЕ pool_exhausted-проверки намеренно. Тот флаг
                # ставится по Panic(0x11) из Aave IRS — «резерв Aave по этому коллатералю
                # пуст» — и до фикса его `continue` пропускал весь актив целиком, включая
                # Morpho. У Morpho своя ликвидность в своём рынке: состояние резерва Aave
                # не имеет к нему НИКАКОГО отношения, а глушило файры на 6h.
                #
                # F3 (пролив 30/31.08): кандидаты каскада обходятся ПАРАЛЛЕЛЬНО.
                # Было — `await try_execute(...)` по одному, а внутри каждого ~300 мс
                # ончейн-confirm'а: каскад из 10 кандидатов в одном рынке = 3 секунды
                # сериализованных подтверждений = полтора блока Base только на очередь.
                # asyncio.to_thread внутри гейта (C2) снимал блокировку event loop, но
                # обход кандидатов оставался последовательным. Кап тот же
                # (effective_max_tx), лейны разведены по индексу заранее, дедуп по
                # заёмщику держит try_claim внутри гейта — параллельный вход безопасен.
                if _MORPHO_ACTIVE and not _morpho_merged and fired_this_asset < effective_max_tx:
                    # LOAN-LEG (2026-09-21): кандидаты по ОБЕИМ ногам. Раньше здесь был
                    # только коллатеральный бакет, и позиция рынка cbBTC/WETH на тике WETH
                    # не поднималась вовсе — её дотягивал WARM-воркер через _notify_update
                    # по бакету коллатераля, то есть уже после запечатанного блока.
                    await _hot_prep.yield_if_hot()   # HY: отбор синхронный — не в окне подписи
                    _mcands = (await asyncio.to_thread(_morpho_candidates_for_asset, asset, price)
                               if _LOOP_YIELD else _morpho_candidates_for_asset(asset, price))   # LY2
                    _n_loan = _morpho_loan_leg_count(asset, _mcands)
                    if _n_loan:
                        print(f"[SNIPER] morpho {asset} candidates={len(_mcands)} "
                              f"loan_leg={_n_loan}")
                    if _MORPHO_SLIDING_WINDOW and _mcands:
                        # BR18a: окно вместо пачек с барьером; полосы — по индексу, как было.
                        _mlanes_all = _morpho_batch_lanes(_mcands, _tick_fire_idx)

                        def _run_one(_i, _c=_mcands, _l=_mlanes_all, _asset=asset,
                                     _tw=t_wake_asset, _mp=effective_min_profit,
                                     _md=effective_drift_max):
                            _mb, _mpos, _mhf = _c[_i]
                            return _adapters.get_adapter_for(_mpos).try_execute(
                                _mb, _mpos,
                                getattr(_mpos, "collateral_symbol", "") or _asset,
                                _mpos.debt_symbol, price, _mhf,
                                _tw, account, contract_addr, _mp, _md,
                                operator=_l[_i],
                            )

                        _nf = await _morpho_dispatch(
                            len(_mcands), _run_one,
                            max(0, effective_max_tx - fired_this_asset), _MORPHO_PARALLEL,
                            on_error=lambda _i, _e, _a=asset:
                                print(f"[SNIPER] morpho candidate error {_a}: {_e}"))
                        fired_this_asset += _nf
                        _tick_fire_idx += _nf
                    for _off in (range(0, len(_mcands), _MORPHO_PARALLEL)
                                 if not _MORPHO_SLIDING_WINDOW else ()):
                        if fired_this_asset >= effective_max_tx:
                            break
                        _batch = _mcands[_off:_off + _MORPHO_PARALLEL]
                        _mlanes = _morpho_batch_lanes(_batch, _tick_fire_idx)   # B6
                        _mcoros = [
                            # coll_symbol берём из самой позиции, а не из `asset`: для
                            # долговой ноги `asset` — это символ ЗАЙМА, и подставлять его
                            # как коллатераль нельзя (гейт лечит это через record, но
                            # врать ему незачем).
                            _adapters.get_adapter_for(_mpos).try_execute(
                                _mb, _mpos,
                                getattr(_mpos, "collateral_symbol", "") or asset,
                                _mpos.debt_symbol, price, _mhf,
                                t_wake_asset, account, contract_addr, effective_min_profit,
                                effective_drift_max,
                                operator=_mlanes[_i],
                            )
                            for _i, (_mb, _mpos, _mhf) in enumerate(_batch)
                        ]
                        for _r in await asyncio.gather(*_mcoros, return_exceptions=True):
                            if _r is True:
                                fired_this_asset += 1
                                _tick_fire_idx   += 1
                            elif isinstance(_r, BaseException):
                                print(f"[SNIPER] morpho candidate error {asset}: {_r}")

                _exhaust_until = _get_asset_pool_exhausted().get(asset, 0)
                if _exhaust_until > time.time():
                    _skip("pool_exhausted_reactive")
                    continue

                _frag_state   = _get_fragility(asset)
                fragility_mul = 1.0 + (_frag_state["fragility_score"] if _frag_state else 0.0)

                # ── COLLATERAL-SIDE ──────────────────────────────────────────
                # FIX-4.3 (C8): ref_price → urgency-ранжирование (abs(ratio-0.999),
                # зомби ratio<0.97 в хвост). Без него get_nearest отдавал liq DESC =
                # самые подводные зомби первыми → при cap кандидатов boundary-позиции
                # не доходили до gate chain («3 TX из 10 худших»).
                targets       = get_nearest(asset, 2000, ref_price=price)
                positions     = get_positions(asset) if targets else {}
                asset_mul     = _get_asset_trigger_mul(asset)
                asset_win_rate = _get_win_rate(asset)
                now_ts        = time.time()
                cooldowns     = _get_cooldowns()

                candidates = []

                # Oracle-confirmed bypass state for this asset tick (computed once).
                # Used below to skip CEX trigger gate when oracle is on-chain-confirmed
                # and deeply below liq_price (BUG-CEX-BLOCK fix 2026-06-08).
                _asset_oracle_p         = get_oracle_price(asset)
                _asset_ws_lead          = get_ws_lead_ms(asset)
                _asset_oracle_confirmed = (_asset_ws_lead is not None and _asset_ws_lead <= 0)

                for borrower in targets:
                    pos = positions.get(borrower)
                    if not pos or pos.liq_price <= 0:
                        continue

                    # FIX-5.1: same-asset (coll==debt) — HF price-инвариантен, ценовые
                    # триггеры этого пути невалидны; fire через SNIPER TARGETS (sweeper).
                    if pos.debt_symbol == asset:
                        continue

                    base_trigger = pos.pre_trigger_price if pos.pre_trigger_price > 0 else pos.liq_price
                    velocity     = get_hf_velocity(borrower)
                    velocity_mul = 1.0
                    if velocity is not None and velocity < 0:
                        velocity_mul = 1.0 + min(abs(velocity) / abs(config.HF_VELOCITY_IMMINENT), 2.0)

                    effective_buf = config.PREDICTIVE_TRIGGER_BUFFER * velocity_mul * aggr_trigger_mul * asset_mul * fragility_mul
                    if velocity is not None and velocity < 2 * config.HF_VELOCITY_IMMINENT:
                        buf_cap = 0.008
                    elif fragility_mul > 1.5:
                        buf_cap = 0.007
                    else:
                        buf_cap = 0.005
                    effective_buf = min(effective_buf, buf_cap)
                    trigger = max(base_trigger, pos.liq_price * (1 + effective_buf))

                    # FIX-4.3: targets теперь в urgency-порядке (не liq DESC) — break
                    # по «дальше только менее ликвидируемые» больше невалиден, только continue.
                    if (not is_correlated_debt_pair(asset, pos.debt_symbol)) and price > pos.liq_price * 1.009:
                        continue

                    _time_to_liq_fire = False
                    if price > trigger and velocity is not None and velocity < 0:
                        current_hf = price / pos.liq_price
                        if current_hf > 1.0:
                            time_to_liq_sec = (current_hf - 1.0) / abs(velocity)
                            if time_to_liq_sec < getattr(config, "NETWORK_LATENCY_BUDGET_SEC", 3.0):
                                _time_to_liq_fire = True
                                _skip("ttl_early_fire")

                    _is_corr_pair   = is_correlated_debt_pair(asset, pos.debt_symbol)
                    _ratio_hf_spot  = None
                    if _is_corr_pair:
                        _ratio_hf_spot = _corr_ratio_hf(asset, pos.debt_symbol, pos, oracle=False)
                        if _ratio_hf_spot is None or _ratio_hf_spot > 1.0 + effective_buf:
                            continue
                    elif price > trigger and not _time_to_liq_fire:
                        # BUG-CEX-BLOCK (2026-06-08): when Chainlink oracle is confirmed
                        # on-chain (ws_lead=0) and oracle_p is far enough below liq_price,
                        # bypass the CEX trigger gate. Prevents 30+ second delays when
                        # Binance bounces above liq_price while oracle is already confirmed
                        # below it — we were missing real liquidation windows.
                        # Threshold ORACLE_CONFIRMED_BYPASS_DEPTH (default 0.998 = 0.2%
                        # below liq): borderline positions (< 0.2%) still require CEX
                        # confirmation since they carry high revert risk regardless.
                        _bypass_depth = getattr(config, "ORACLE_CONFIRMED_BYPASS_DEPTH", 0.998)
                        _oracle_bypass = (
                            not _is_corr_pair
                            and _asset_oracle_confirmed
                            and _asset_oracle_p is not None
                            and pos.liq_price > 0
                            and _asset_oracle_p / pos.liq_price < _bypass_depth
                        )
                        if not _oracle_bypass:
                            continue

                    _dbg_hf = (
                        _ratio_hf_spot if (_is_corr_pair and _ratio_hf_spot is not None)
                        else (price / pos.liq_price if pos.liq_price > 0 else 0.0)
                    )
                    # FIX-GS-CTX-LEAK (2026-07-26): пре-фильтры цикла живут ВНЕ gate chain —
                    # без явного ctx их _skip() писался на предыдущего заёмщика (см.
                    # gate_skip_ctx в sniper_gates). Теперь строка идёт на своего.
                    with _gate_skip_ctx(borrower, asset, pos.debt_symbol, _dbg_hf, t_wake, pos):
                        if is_executing(borrower):
                            _skip("executing")
                            continue
                        if cooldowns.get(borrower, 0) > now_ts:
                            _skip("cooldown")
                            continue
                        if (is_contract_revert_blocked(borrower)
                                and getattr(pos, "pre_profit", 0.0) < config.DEEP_LIQ_OVERRIDE_MIN_PROFIT_USD):
                            _skip("contract_revert_blocked")
                            continue

                        if pos.debt_amount < MIN_DEBT_USD or (pos.debt_amount > SKIP_DEBT_USD and not _is_corr_pair):
                            _skip("size")
                            continue
                        if pos.pre_profit < effective_min_profit:
                            _skip("low_profit")
                            continue
                        if pos.pre_computed_at == 0:
                            _skip("no_precompute")
                            if 0 < _dbg_hf < 1.001:
                                try:
                                    from queues.positions_queue import add_addresses as _qp, PRIORITY_HOT as _ph
                                    _qp([borrower], priority=_ph)
                                except Exception:
                                    pass
                            continue

                    _score_price = (
                        _ratio_hf_spot * pos.liq_price
                        if _ratio_hf_spot is not None and pos.liq_price > 0 else price
                    )
                    score = _candidate_score(pos, velocity, _score_price, asset_win_rate)
                    print(
                        f"[SNIPER_CANDIDATE] {borrower[:10]}... {asset}/{pos.debt_symbol} "
                        f"hf={_dbg_hf:.4f} score={score:.3f} profit=${pos.pre_profit:.2f}"
                    )
                    candidates.append((borrower, pos, score))
                    if len(candidates) >= effective_max_candidates:
                        break

                candidates.sort(key=lambda x: x[2], reverse=True)
                candidates = candidates[:effective_max_candidates]

                # ── BATCH ATTEMPT ──────────────────────────────────────────────
                # Group Balancer-eligible candidates by debt_symbol and try to fire
                # the largest group as a single liquidateManyBalancer() TX.
                # Fired borrowers are tracked so the single-fire loop skips them.
                _batch_fired: set[str] = set()
                if getattr(config, "BATCH_ENABLED", True) and fired_this_asset < effective_max_tx:
                    _b_min = getattr(config, "BATCH_MIN_SIZE", 2)
                    _b_max = getattr(config, "BATCH_MAX_SIZE", 5)
                    _debt_groups: dict[str, list] = {}
                    for _bc, _pc, _sc in candidates:
                        if getattr(_pc, "pre_use_balancer", False):
                            _debt_groups.setdefault(
                                getattr(_pc, "debt_symbol", ""), []
                            ).append((_bc, _pc, _sc))
                    # Try largest debt group first (most revenue per TX)
                    for _dsym, _grp in sorted(
                        _debt_groups.items(), key=lambda x: len(x[1]), reverse=True
                    ):
                        if len(_grp) < _b_min:
                            continue
                        _batch_ok = await _try_execute_batch_aio(
                            _grp, asset, _dsym,
                            account, contract_addr, t_wake,
                            oracle_confirmed=_asset_oracle_confirmed,
                        )
                        if _batch_ok:
                            # Track up to _b_max borrowers from the group as batch-fired.
                            # Borrowers not claimed in the batch still have is_executing=False,
                            # but their precompute is typically stale or borderline — single
                            # gates will handle them correctly. We skip them here to avoid
                            # a redundant gate-chain round for positions that just missed the
                            # batch due to gas/depth trim (they'll be retried next tick).
                            _batch_fired = {b for b, _, _ in _grp[:_b_max]}
                            fired_this_asset += 1
                            _tick_fire_idx   += 1
                            break

                for borrower, pos, _ in candidates:
                    if borrower in _batch_fired:
                        continue
                    if fired_this_asset >= effective_max_tx:
                        break
                    # Phase 3: await _try_execute_aio — gate chain в event loop, нет GIL
                    ok = await _adapters.get_adapter_for(pos).try_execute(
                        borrower, pos, asset, pos.debt_symbol, price,
                        (_corr_ratio_hf(asset, pos.debt_symbol, pos, oracle=False) or (price / pos.liq_price)),
                        t_wake, account, contract_addr, effective_min_profit, effective_drift_max,
                        operator=_pick_protocol_lane(pos, _tick_fire_idx),
                    )
                    if ok:
                        fired_this_asset += 1
                        _tick_fire_idx   += 1

                # ── DEBT-SIDE ────────────────────────────────────────────────
                if fired_this_asset < effective_max_tx:
                    debt_positions = get_positions_by_debt(asset)
                    for borrower, pos in debt_positions.items():
                        if fired_this_asset >= effective_max_tx:
                            break
                        if pos.debt_liq_price <= 0:
                            if borrower not in _debt_no_liq_warned:
                                _debt_no_liq_warned.add(borrower)
                                print(f"[SNIPER] DEBT_NO_LIQ_PRICE {borrower[:10]}... {getattr(pos, 'collateral_symbol', '?')}/{asset}")
                            continue
                        if is_correlated_debt_pair(pos.collateral_symbol, pos.debt_symbol):
                            continue
                        if price < get_debt_trigger_price(pos):
                            continue
                        coll_sym_found = pos.collateral_symbol
                        if not coll_sym_found:
                            continue
                        debt_hf   = compute_debt_hf(pos, price)
                        coll_price = get_price(coll_sym_found)
                        if not coll_price or coll_price <= 0 or pos.liq_price <= 0:
                            continue
                        ok = await _adapters.get_adapter_for(pos).try_execute(
                            borrower, pos, coll_sym_found, pos.debt_symbol, coll_price,
                            debt_hf, t_wake, account, contract_addr, effective_min_profit,
                            effective_drift_max, is_debt_side=True,
                            operator=_pick_protocol_lane(pos, _tick_fire_idx),
                        )
                        if ok:
                            fired_this_asset += 1
                            _tick_fire_idx   += 1

                # ── REVERSE-CORR DEBT ────────────────────────────────────────
                if asset in _REVERSE_CORR_DEBT_SYMBOLS and fired_this_asset < effective_max_tx:
                    _rev_base = "WBTC" if asset == "tBTC" else "WETH"
                    _rev_base_price = get_price(_rev_base) or 0.0
                    if _rev_base_price > 0:
                        for _rb, _rpos in get_positions(_rev_base).items():
                            if fired_this_asset >= effective_max_tx:
                                break
                            if getattr(_rpos, "debt_symbol", "") != asset:
                                continue
                            if _rpos.debt_amount < MIN_DEBT_USD or _rpos.liq_price <= 0:
                                continue
                            _rev_ratio = _corr_ratio_hf(_rev_base, asset, _rpos, oracle=False)
                            if _rev_ratio is None or _rev_ratio > 1.0 + config.PREDICTIVE_TRIGGER_BUFFER:
                                continue
                            ok = await _adapters.get_adapter_for(_rpos).try_execute(
                                _rb, _rpos, _rev_base, asset, _rev_base_price, _rev_ratio,
                                t_wake, account, contract_addr, effective_min_profit,
                                effective_drift_max, is_debt_side=False,
                                operator=_pick_protocol_lane(_rpos, _tick_fire_idx),
                            )
                            if ok:
                                fired_this_asset += 1
                                _tick_fire_idx   += 1

                # ── COMPOUND (isolated watchlist, Option B / B6) ─────────────
                # Compound positions live in their OWN watchlist (cache.compound_watchlist),
                # never the shared Aave one. Iterate it for this asset and dispatch via the
                # protocol-aware adapter → CompoundAdapter.try_execute (Comet gate). The gate
                # fires on the feeder's fresh on-chain isLiquidatable confirmation; the price
                # wake just gives it a chance to run. Fully skipped when Compound is disabled.
                if _COMPOUND_ACTIVE and fired_this_asset < effective_max_tx:
                    for _cb, _cpos in _compound_wl.get_positions(asset).items():
                        if fired_this_asset >= effective_max_tx:
                            break
                        if _cpos.liq_price <= 0:
                            continue
                        _chf = price / _cpos.liq_price
                        ok = await _adapters.get_adapter_for(_cpos).try_execute(
                            _cb, _cpos, asset, _cpos.debt_symbol, price, _chf,
                            t_wake, account, contract_addr, effective_min_profit,
                            effective_drift_max,
                            operator=_pick_protocol_lane(_cpos, _tick_fire_idx),
                        )
                        if ok:
                            fired_this_asset += 1
                            _tick_fire_idx   += 1

            # ── SNIPER TARGETS ───────────────────────────────────────────────
            _st_list = _get_sniper_targets()
            if _st_list:
                _st_wl = _watchlist_snapshot()
                _st_lookup: dict[str, tuple] = {}
                for _sta, _stp in _st_wl.items():
                    for _stb, _stpos in _stp.items():
                        if _stb not in _st_lookup:
                            _st_lookup[_stb] = (_sta, _stpos)

                _st_cd  = _get_cooldowns()
                _st_fired = 0
                for _st_borrower in _st_list:
                    if _st_fired >= effective_max_tx:
                        break
                    if is_executing(_st_borrower):
                        _skip("st_executing")
                        continue
                    if _st_cd.get(_st_borrower, 0) > t_wake:
                        _skip("st_cooldown")
                        continue
                    _st_entry = _st_lookup.get(_st_borrower)
                    if not _st_entry:
                        continue
                    _st_coll_asset, _st_pos = _st_entry
                    # FIX-2.1 slow-sweeper: attack_refresh кладёт sweeper-позиции сюда
                    # через add_target. Подтверждённый on-chain HF<1 обходит ценовые
                    # фильтры этого пути (CEX/liq-прокси может врать при кривом
                    # liq_price у multi-collateral — кейс rETH 4.5 мин hf<1 без fire).
                    _st_sweep = _sweeper_confirmed(_st_pos, t_wake)
                    if _st_pos.liq_price <= 0:
                        continue
                    if _st_pos.pre_computed_at == 0 and not _st_sweep:
                        # sweeper: gate 7 в _try_execute_aio сделает inline precompute
                        continue
                    # FIX-GS-CTX-LEAK (2026-07-26): цену тянем ДО revert-гейта, чтобы у
                    # skip-лога был свой hf-прокси (ctx больше не наследуется от соседа).
                    _st_price = get_price(_st_coll_asset)
                    if not _st_price or _st_price <= 0:
                        continue
                    _st_hf_proxy = _st_price / _st_pos.liq_price if _st_pos.liq_price > 0 else 0.0
                    if (is_contract_revert_blocked(_st_borrower)
                            and _st_pos.pre_profit < config.DEEP_LIQ_OVERRIDE_MIN_PROFIT_USD
                            and not _st_sweep):
                        with _gate_skip_ctx(_st_borrower, _st_coll_asset, _st_pos.debt_symbol,
                                            _st_hf_proxy, t_wake, _st_pos):
                            _skip("st_contract_revert_blocked")
                        continue
                    if is_correlated_debt_pair(_st_coll_asset, _st_pos.debt_symbol):
                        _st_hf = _corr_ratio_hf(_st_coll_asset, _st_pos.debt_symbol, _st_pos, oracle=False)
                        if (_st_hf is None or _st_hf >= 1.0) and not _st_sweep:
                            continue
                    else:
                        # FIX-5.1: same-asset — USD-прокси невалиден, только sweeper.
                        if _st_coll_asset == _st_pos.debt_symbol and not _st_sweep:
                            continue
                        _st_hf = _st_price / _st_pos.liq_price
                        if _st_hf >= HF_EXECUTION_THRESHOLD and not _st_sweep:
                            continue
                    if _st_sweep:
                        # On-chain HF — истина: гейты 6/7 (close factor 50/100%) и
                        # attack-window проверки должны видеть реальный HF, а не прокси.
                        _st_hf = _st_pos.onchain_hf
                    if _st_pos.pre_profit < effective_min_profit:
                        with _gate_skip_ctx(_st_borrower, _st_coll_asset, _st_pos.debt_symbol,
                                            _st_hf or _st_hf_proxy, t_wake, _st_pos):
                            _skip("st_low_profit")
                        continue
                    ok = await _adapters.get_adapter_for(_st_pos).try_execute(
                        _st_borrower, _st_pos, _st_coll_asset, _st_pos.debt_symbol,
                        _st_price, _st_hf, t_wake, account, contract_addr,
                        effective_min_profit, effective_drift_max,
                    )
                    if ok:
                        _st_fired += 1

        except Exception as _scan_err:
            print(f"[SNIPER_SCAN] error: {_scan_err}")
            await asyncio.sleep(0.1)


async def _oracle_logs_runner(account, contract_addr) -> None:
    """HL-OL (28.10): oracle_logs_loop (getLogs раз в 250 мс, резервное подтверждение раундов) — в своём
    потоке со своим event loop. В hot loop его TLS (переподключение после ротации/400/403 узлов) стоял
    ~250 мс на раз: после HL — 5 из 8 последних LOOP_STALL (`ssl._create/write/unwrap <
    web3_factory.make_request < oracle_logs_loop`). Результаты — update_oracle_price / notify_update,
    оба потокобезопасны (notify_update будит hot loop через call_soon_threadsafe).
    ORACLE_LOGS_OWN_THREAD=0 — в hot loop, как было."""
    if not getattr(config, "ORACLE_LOGS_OWN_THREAD", True):
        await oracle_logs_loop(account, contract_addr)
        return

    def _run() -> None:
        try:
            asyncio.run(oracle_logs_loop(account, contract_addr))
        except Exception as e:
            print(f"[ORACLE_AIO] oracle_logs thread error: {type(e).__name__}: {str(e)[:120]}")

    t = threading.Thread(target=_run, name="oracle_logs", daemon=True)
    t.start()
    print("[ORACLE_AIO] oracle_logs_loop — свой поток (HL-OL)")
    while t.is_alive() and not KILL_EVENT.is_set():
        await asyncio.sleep(5.0)


async def hot_main() -> None:
    """Phase 3: единственный asyncio event loop для hot path.

    Запускает все coroutines через asyncio.gather():
    - price_feed_loop:    AsyncWeb3 WS → inline _scan_watchlist
    - oracle_logs_loop:   getLogs каждые 250ms → oracle confirmation
    - flashblocks_feed (own thread, main.py): preconf block → PRE_EVENT detection
    - _scan_loop:         main candidate scan, await _try_execute_aio()
    - _maintenance_loop:  GC, hourly maint, skip log
    - _pre_event_loop:    PRE_EVENT fast lane

    Один event loop = один OS-тред = нет GIL между coroutines во время IO.
    Gate chain (_try_execute_aio) выполняется атомарно между await точками.
    """
    from services.wallet import get_account
    from web3 import Web3
    from cache.execution_state import set_nonce_hint

    # Фаза 4 (Этап 0.3): регистрируем hot loop для async-побудок price_cache
    # и инициализируем broadcast (aiohttp-сессии) в ЭТОМ loop'е — отдельный
    # _aio_loop-тред удалён.
    register_hot_loop(asyncio.get_running_loop())
    # G2 (пролив 2026-09-02): дефолтный executor этого loop'а — это тот самый пул, в
    # котором исполняется КАЖДЫЙ `asyncio.to_thread` горячего пути (ончейн-confirm
    # Morpho, _fetch_applied_price, _fetch_borderline_hf, _emergency_liq_refresh).
    # По умолчанию его размер = min(32, os.cpu_count() + 4) = 6 на двух vCPU Virginia,
    # при MORPHO_PARALLEL_CANDIDATES=8. Каскад кандидатов вставал в очередь на слоты и
    # платил за это блоками Base (2 625 мс до отправки против 512 мс 30.08). Работа
    # чисто I/O — HTTP eth_call, GIL на время запроса отпущен, — поэтому потоков нужно
    # столько, сколько параллельных запросов, а не сколько ядер.
    try:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        _hot_workers = max(8, int(getattr(config, "HOT_LOOP_EXECUTOR_WORKERS", 32)))
        asyncio.get_running_loop().set_default_executor(
            _TPE(max_workers=_hot_workers, thread_name_prefix="hot_io"))
        print(f"[SNIPER] hot-loop executor: {_hot_workers} потоков "
              f"(дефолт был min(32, cpu+4) = {min(32, (os.cpu_count() or 1) + 4)})")
    except Exception as _e:
        print(f"[SNIPER] executor setup failed: {_e}")
    await init_broadcast_aio()

    account       = get_account()
    contract_addr = Web3.to_checksum_address(CONTRACT_ADDRESS)

    # Bootstrap primary nonce from chain — execution_worker is dormant (FAST_LANE_ENABLED=False),
    # so we must init here; allocate_nonce() returns -1 (no_nonce skip) until this runs.
    # BUG-NONCE-BOOTSTRAP (2026-06-08, Arbitrum era, same risk applies on Base): a CDN/replica
    # proxy RPC can return a stale/cached nonce (e.g. 2740 when chain is at 3022) → all fires
    # get "nonce too low" and never land. Use RPC_NATIVE (base.org — the official Base RPC,
    # least likely to be a stale replica) which returns the live pending nonce.
    _nonce_rpc = config.RPC_NATIVE or config.RPC_WARM
    try:
        _w3_nonce = Web3(Web3.HTTPProvider(_nonce_rpc, request_kwargs={"timeout": 5.0}))
        _chain_nonce = _w3_nonce.eth.get_transaction_count(account.address, "pending")
        set_nonce_hint(_chain_nonce)
        print(f"[HOT_MAIN] primary nonce bootstrapped: {_chain_nonce} ({account.address[:10]}…)")
    except Exception as _ne:
        print(f"[HOT_MAIN] WARNING: nonce bootstrap failed ({_ne}) — fires will be blocked until receipt_collector syncs")

    # Bootstrap extra operator nonces (Aave: KEY1..4 via the legacy module global)
    for _op_acc in _OPERATOR_ACCOUNTS:
        try:
            _op_nonce = _w3_nonce.eth.get_transaction_count(_op_acc.address, "pending")
            _op_pool.register(_op_acc, _op_nonce)
        except Exception as _ope:
            print(f"[HOT_MAIN] WARNING: operator nonce bootstrap failed {_op_acc.address[:10]}: {_ope}")

    # A3: register each OTHER protocol's dedicated op_pool wallets with independent nonce.
    # No-op until <PROTO>_OPERATOR_KEY_N are provisioned in .env (Phase B/C/E). Aave's pool
    # lanes (KEY1..4) are already registered above and skipped here by address.
    for _ad in _adapters.enabled_adapters():
        if _ad.name == "aave":
            continue
        for _pacc in _ad.pool_operators:
            if _op_pool.is_registered(_pacc):
                continue
            try:
                _pn = _w3_nonce.eth.get_transaction_count(_pacc.address, "pending")
                _op_pool.register(_pacc, _pn)
                print(f"[HOT_MAIN] {_ad.name} operator registered: {_pacc.address[:10]}… nonce={_pn}")
            except Exception as _pe:
                print(f"[HOT_MAIN] WARNING: {_ad.name} operator nonce bootstrap failed {_pacc.address[:10]}: {_pe}")

    # Bootstrap gas price from chain: use baseFeePerGas from latest block + 15% buffer
    # to ensure maxFeePerGas > baseFee even on first fire after restart.
    # eth.gas_price may lag during cascade spikes; baseFeePerGas is authoritative.
    try:
        _latest_blk = _w3_nonce.eth.get_block('latest')
        _base_fee_wei = getattr(_latest_blk, 'baseFeePerGas', 0) or _w3_nonce.eth.gas_price
        _chain_gas_wei = max(int(_base_fee_wei * 1.15), int(config.BASE_MIN_GAS_PRICE_WEI * 1.1))
        _chain_gas_gwei = _chain_gas_wei / 1e9
        from cache.gas_cache import (update_gas_price as _upd_gas,
                                     update_base_fee_wei as _upd_base_fee)
        _upd_gas(_chain_gas_gwei)
        _upd_base_fee(_base_fee_wei)   # RAW baseFee для type-2 ставки (fixplan C1)
        print(f"[HOT_MAIN] gas price bootstrapped: {_chain_gas_gwei:.4f} gwei (baseFee={_base_fee_wei/1e9:.4f})")
    except Exception as _ge:
        print(f"[HOT_MAIN] WARNING: gas bootstrap failed ({_ge}) — using default 0.005 gwei")

    # Gate skip drain thread (записи в DB — sync, нельзя перевести в async без переделки DB)
    threading.Thread(target=_gate_skip_drain_loop, daemon=True, name="gate_skip_drain").start()

    # raw_rpc_sender warmup (для cold pool / oracle checks)
    try:
        from services.raw_rpc_sender import warmup as _raw_warmup
        _raw_warmup(_BROADCAST_URLS)
    except Exception as _rw:
        print(f"[SNIPER_LOOP] raw_rpc_sender warmup failed: {_rw}")

    print(
        f"[HOT_MAIN] Phase 3 started — asyncio event loop, "
        f"{len(_BROADCAST_URLS)} HTTP + {len(_wss_senders)} WSS broadcast, "
        f"max {MAX_TX_PER_TICK} tx/tick"
    )

    gc.disable()  # manual GC в _maintenance_loop

    await asyncio.gather(
        price_feed_loop(account, contract_addr),
        _oracle_logs_runner(account, contract_addr),   # HL-OL: в своём потоке и loop'е
        _broadcast_keepalive_aio(),
        _loop_lag_monitor_aio(),     # BR17c
        _scan_loop(account, contract_addr),
        _maintenance_loop(account, contract_addr),
        _run_pre_event_fast_lane(account, contract_addr),
        _morpho_armed_loop(account, contract_addr),
    )


def sniper_loop() -> None:
    """Entry point — Phase 3: asyncio.run(hot_main()).

    Вызывается из main.py в daemon thread.
    asyncio.run() создаёт event loop в этом треде и блокируется до завершения hot_main().
    Sync cold-path workers (hf_batch, position_breakdown, borrow_scanner и др.)
    продолжают работать в своих тредах и пишут в shared caches через GIL-atomic ops.
    """
    asyncio.run(hot_main())
