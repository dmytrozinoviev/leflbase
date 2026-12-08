import time
import threading
import logging

logger = logging.getLogger(__name__)

from core.event_bus import subscribe, publish as _publish
from core.event_types import HF_BATCH, HF_CROSS, RAW_OPPORTUNITY
from core.adapters import registry as _adapters  # A1: per-protocol calldata dispatch


from analysis.opportunity import Opportunity
from analysis.profit_simulator import simulate_profit
from analysis.candidate_pruner import prune_candidates
from analysis.scorer import calculate_score
from analysis.calldata_encoder import (
    encode_liquidate,
    encode_liquidate_balancer_debt as _encode_liquidate_balancer_debt,
    encode_liquidate_aerodrome as _encode_liquidate_aerodrome,
    encode_liquidate_aerodrome_atoken as _encode_liquidate_aerodrome_atoken,  # V18-1
    # encode_liquidate_camelot_residual удалён (FIX-VENUE-RESIDUAL 2026-06-11, and the
    # Solidity function it targeted never existed post-v19 — dead code, removed Phase 7):
    # venue=aerodrome debt==WETH идёт через liquidateAerodrome с пустым tail.
    # encode_liquidate_fluid/_split(_atoken) — Fluid venue disabled 2026-08-12 (§7-R P0):
    # pool addresses were leftover Arbitrum ones pointing at wrong Base pools. Solidity
    # liquidateFluid/liquidateSplit still exist (unreachable) but Python never selects
    # venue="fluid"/"split" anymore (see profit_simulator.py), so these encoders have no
    # caller. Not removed from calldata_encoder.py itself — still matches live ABI.
    encode_uniswap_path,
)
from analysis.profit_router import select_best_route as _select_route
from analysis.ttl_engine import compute_ttl, classify_eta
from analysis.hf_transition_detector import get_velocity_score_boost as _hf_velocity_boost
from analysis.adaptive_threshold_engine import get_thresholds as _get_thresholds
from analysis.replay_simulator import record_miss as _record_miss
from analysis.liquidation_radar import get_borrower_cluster_size as _cluster_size
from analysis.debt_side_utils import get_live_debt_usd, is_correlated_debt_pair as _is_corr_pair

from cache.execution_state import is_executing, get_nonce_hint as _get_nonce_hint
from cache.watchlist_cache import get_borrower_position, get_borrower_position_any
from cache.price_cache import get_price
try:
    from cache.gas_cache import get_gas_price
except ImportError:
    def get_gas_price() -> float:
        return 0.020  # Arbitrum min gas in gwei
from cache.ttl_cache import get_price_history
from cache import log_throttle as _log_throttle

import db.database as db
import services.worker_health_monitor as _health

from cache import sniper_targets as _sniper_cache

import config
from config import (
    CLOSE_FACTOR,
    MIN_PROFIT_USD,
    MIN_PGR,
    MIN_DEBT_USD,
    MAX_DEBT_USD,
    SKIP_DEBT_USD,
    DEBT_TOKENS,
    AERODROME_TICK_SPACING,
    HF_ATTACK_THRESHOLD,
    HF_EXECUTION_THRESHOLD,
    GAS_MULTIPLIER_ATTACK,
    SNIPER_AUTO_PROFIT_USD,
    SNIPER_ALERT_PROFIT_USD,
    TELEGRAM_ALLOWED_USER_IDS,
    is_stablecoin,
)

try:
    from tg import notifier as _tg
except Exception:
    _tg = None

try:
    from analysis.opportunity_fusion import build_fusion_calldata as _build_fusion
except Exception:
    _build_fusion = None

# Packed UniV3 path offset: skip first hop (20-byte token addr + 3-byte fee = 23 bytes)
# Strips the LST→WETH leg; remaining bytes = WETH→debt tail path (or empty if debt==WETH).
_LST_FIRST_HOP_BYTES = 23

# V18-1: Aave aToken addresses for LST collaterals on Arbitrum One.
# Resolved at runtime by aave_utilization_monitor; shared via module-level dict reference.
# Falls back to empty dict if monitor not started yet — atoken_calldata will be None.
try:
    from workers.aave_utilization_monitor import _atoken_by_symbol as _ATOKEN_BY_SYMBOL
except Exception:
    _ATOKEN_BY_SYMBOL: dict[str, str] = {}


def _tx_deadline() -> int:
    return int(time.time()) + config.TX_DEADLINE_SEC


def _build_liq_calldata(
    result: dict,
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    collateral_symbol: str,
    deadline: int | None = None,
) -> tuple[bytes, bytes | None]:
    """Select and encode liquidation calldata based on swap_venue from profit_simulator.

    Returns (calldata, atoken_calldata) where atoken_calldata is the V18-1 aToken
    fallback (receiveAToken=true path) or None when not applicable.

    deadline: on-chain checkDeadline value. None → _tx_deadline() (now+30s, decision
    path fires immediately from priority queue). Pass deadline=0 from the breakdown/
    presign path — pre_calldata is presigned and fired later on a price trigger, so a
    30s expiry would revert "FL: EXPIRED"; deadline==0 disables the check (contract:
    `require(deadline == 0 || block.timestamp <= deadline)`).
    """
    venue = result.get("swap_venue", "uniswap")
    _dl = _tx_deadline() if deadline is None else deadline

    if venue == "aerodrome":
        # §7-R P1 (2026-08-12): fail-closed on missing tick-spacing entry. The old
        # `.get((collateral_symbol, "WETH"), 1)` default silently produced a
        # plausible-looking tickSpacing=1 for pairs with no configured Aerodrome pool
        # at all (AERODROME_TICK_SPACING has 7 entries but only weETH/wstETH/ezETH are
        # ever reachable here today — see LST_AERODROME_FLUID_SYMBOLS in config.py; if
        # that set is ever widened without a matching (symbol,"WETH") entry, e.g. LBTC
        # whose real Aerodrome route is LBTC/cbBTC not LBTC/WETH, the default would
        # target a nonexistent pool instead of failing loudly).
        tick_spacing = AERODROME_TICK_SPACING.get((collateral_symbol, "WETH"))
        if tick_spacing is not None:
            tail = swap_path[_LST_FIRST_HOP_BYTES:] if len(swap_path) > _LST_FIRST_HOP_BYTES + 20 else b""
            # FIX-VENUE-RESIDUAL (2026-06-11): liquidateCamelotResidual был удалён из v19
            # (-OP_CAMELOT_RESIDUAL_LIQ) — то же верно для его Phase-7 наследника
            # liquidateAerodromeResidual, который никогда не был написан. liquidateAerodrome
            # обрабатывает debt==WETH сам: tail==b"" → контракт пропускает Step 3
            # (WETH→debt), exactInputSingle свопит весь collateral→WETH, финальный
            # require(finalBalance>=repay+minProfit) держит профит. Для debt==WETH tail
            # пустой; для debt!=WETH — UniV3 WETH→debt путь.
            dl = _dl
            calldata = _encode_liquidate_aerodrome(
                borrower, collateral_asset, debt_asset,
                debt_to_cover_wei, tick_spacing, tail, min_profit_wei,
                deadline=dl,
            )
            # V18-1: aToken fallback (LST market freeze / oracle incident)
            atoken = _ATOKEN_BY_SYMBOL.get(collateral_symbol)
            atoken_calldata = (
                _encode_liquidate_aerodrome_atoken(
                    borrower, collateral_asset, atoken, debt_asset,
                    debt_to_cover_wei, tick_spacing, tail, min_profit_wei,
                    deadline=dl,
                ) if atoken else None
            )
            return calldata, atoken_calldata
        # fail-closed: no (collateral_symbol, "WETH") entry → fall through to plain
        # encode_liquidate() below rather than guessing a tick spacing.

    # venue "fluid"/"split" — disabled 2026-08-12 (§7-R P0). profit_simulator.py never
    # selects these venues anymore (Fluid pool addresses were wrong on Base); if `venue`
    # somehow arrives as one of these (stale caller), fall through to the plain
    # encode_liquidate() below rather than building venue-specific calldata.

    if result.get("use_balancer_flash"):
        return _encode_liquidate_balancer_debt(
            borrower, collateral_asset, debt_asset,
            debt_to_cover_wei, swap_path, min_profit_wei,
            deadline=_dl,
        ), None

    return encode_liquidate(
        borrower, collateral_asset, debt_asset,
        debt_to_cover_wei, swap_path, min_profit_wei,
        deadline=_dl,
    ), None

try:
    from analysis.opportunity_base import make_liquidation_opportunity as _make_raw_opp
except Exception:
    _make_raw_opp = None

# Stage 17: Pre-signing helpers — imported lazily to avoid import-time errors
# when PRIVATE_KEY is not set (e.g. in tests).
_presign_account   = None   # cached primary LocalAccount for signing
_presign_available = None   # None = untested, True/False after first attempt
_presign_all_accounts: list | None = None   # primary + OPERATOR_KEYS accounts (lazy)
_presign_all_accounts_lock = threading.Lock()


def _try_presign(borrower: str, calldata: bytes, gas_multiplier: float) -> None:
    """
    Pre-sign a liquidation tx with nonce window (N, N+1) and store in
    presigned_tx_cache.  Silently no-ops if PRESIGN_ENABLED=False, nonce
    hint is unknown, or any import/signing error occurs.

    Multi-operator (2026-06-06): signs for ALL operators (primary + KEY1..KEY4).
    Each operator's TX stored under its own operator_addr key.
    """
    global _presign_account, _presign_available, _presign_all_accounts

    if not getattr(config, "PRESIGN_ENABLED", True):
        return

    # Lazy-init primary account
    if _presign_available is False:
        return
    if _presign_account is None:
        try:
            from services.wallet import get_account
            _presign_account   = get_account()
            _presign_available = True
        except Exception:
            _presign_available = False
            return

    # Lazy-init all accounts (primary + OPERATOR_KEYS)
    if _presign_all_accounts is None:
        with _presign_all_accounts_lock:
            if _presign_all_accounts is None:
                try:
                    from services.wallet import get_all_accounts
                    _presign_all_accounts = get_all_accounts()
                except Exception:
                    _presign_all_accounts = [_presign_account]

    nonce_hint = _get_nonce_hint()
    if nonce_hint < 0:
        return  # nonce unknown — execution_worker hasn't started yet

    try:
        from web3 import Web3
        from cache.presigned_tx_cache import store as _ps_store, get as _ps_get, PreSignedEntry
        import cache.operator_pool as _op_pool

        # FIX-1.8 (2026-06-10): headroom для presign — presigned TX живёт до 25s,
        # должен переживать спайк base fee (23 отказа "max fee per gas less than
        # block base fee" в пик дампа 14:04–14:06 на проливе 06-05).
        from cache.gas_cache import get_fire_gas_price_wei as _fire_gas_ps
        gas_wei = _fire_gas_ps(gas_multiplier)

        window = getattr(config, "PRESIGN_NONCE_WINDOW", 2)
        primary_addr = _presign_account.address.lower()

        for acct in _presign_all_accounts:
            is_primary = (acct.address.lower() == primary_addr)
            op_key     = "" if is_primary else acct.address  # primary stored under ""

            if is_primary:
                acct_nonce = nonce_hint
            else:
                acct_nonce = _op_pool.get_nonce_for_address(acct.address)
                if acct_nonce is None or acct_nonce < 0:
                    continue  # operator not yet registered

            # Skip re-signing if already have a valid presigned entry for this operator.
            if _ps_get(borrower, acct_nonce, gas_wei, operator_addr=op_key) is not None:
                continue

            entries: list[PreSignedEntry] = []
            for offset in range(window):
                nonce = acct_nonce + offset
                tx = {
                    "to":       Web3.to_checksum_address(config.CONTRACT_ADDRESS),
                    "from":     acct.address,
                    "data":     calldata,
                    "gas":      config.GAS_LIMIT_LIQUIDATION,
                    "gasPrice": gas_wei,
                    "nonce":    nonce,
                    "chainId":  config.CHAIN_ID,
                }
                signed = acct.sign_transaction(tx)
                entries.append(PreSignedEntry(
                    borrower=borrower,
                    nonce=nonce,
                    raw_tx=bytes(signed.raw_transaction),
                    gas_price_wei=gas_wei,
                    operator_addr=op_key,
                ))

            _ps_store(borrower, entries, operator_addr=op_key)

    except Exception:
        pass  # never block hot path on pre-sign error


# Counter of first-entry attack events since last [REFRESH]
_attack_count: int = 0
_attack_count_lock = threading.Lock()

# Shared state for concurrent batch workers (ThreadPoolExecutor in decision_worker).
# Module-level so _process_hf_batch() (called from pool threads) can access them.
_attack_mode_active: set[str] = set()
_attack_mode_lock = threading.Lock()
_sniper_alerted: dict[str, float] = {}
_sniper_alerted_lock = threading.Lock()
_scorer_history: dict = {"n_samples": 0, "avg_ttc_sec": None, "revert_rate": None}
_scorer_history_lock = threading.Lock()
_history_counter: int = 0


def pop_attack_count() -> int:
    global _attack_count
    with _attack_count_lock:
        count = _attack_count
        _attack_count = 0
    return count


def _usd_to_wei(usd: float, symbol: str, decimals: int) -> int:

    if is_stablecoin(symbol):
        price = 1.0
    else:
        price = get_price(symbol)

    if not price or price <= 0:
        return 0

    return int(usd / price * 10 ** decimals)


def _resolve_hf_cross_position(event: dict):
    borrower = event["borrower"]
    asset = event["asset"]
    trigger = event.get("trigger", "collateral_side")
    debt_symbol = event.get("debt_symbol", "")

    if trigger == "debt_side":
        return get_borrower_position_any(asset, debt_symbol, borrower)
    return get_borrower_position(asset, borrower)


def _process_hf_batch(event: dict) -> None:
    """Process one HF_BATCH event. Called from ThreadPoolExecutor in decision_worker.

    Concurrent batches (e.g. WETH + WBTC) run simultaneously on 2 pool workers.
    Shared module-level state (_attack_mode_active, _sniper_alerted, _scorer_history)
    is accessed with locks. Per-batch state (_batch_opps, etc.) is fully local.
    """
    global _attack_count, _history_counter

    asset             = event["asset"]
    candidates        = event["candidates"]
    detected_at       = event.get("detected_at", 0.0)
    event_price       = event.get("price")
    price_event_time  = event.get("price_event_time", detected_at)
    event_source      = event.get("source", "unknown")

    _lst_syms = getattr(config, "LST_COLLATERAL_SYMBOLS", ())
    _is_lst_batch = asset in _lst_syms
    if _is_lst_batch:
        _batch_ttl = getattr(config, "DECISION_BATCH_LST_TTL_SEC", 5.0)
    else:
        _batch_ttl = getattr(config, "DECISION_BATCH_EVENT_TTL_SEC", 1.0)
    if detected_at > 0:
        _batch_age = time.time() - detected_at
        if _batch_age > _batch_ttl:
            if _batch_age > 2.0:
                print(
                    f"[DECISION] skip stale {asset} batch: "
                    f"age={_batch_age*1000:.0f}ms > {_batch_ttl*1000:.0f}ms TTL"
                    f"{' (LST)' if _is_lst_batch else ''}"
                )
            return

    candidates = prune_candidates(candidates)

    # Scorer history — get local snapshot and bump counter under lock.
    # DB refresh (get_scorer_history) happens outside the lock to avoid holding it.
    with _scorer_history_lock:
        _history_counter += len(candidates)
        if _history_counter >= 50:
            _history_counter = 0
            _do_refresh = True
        else:
            _do_refresh = False
        _local_history = dict(_scorer_history)
    if _do_refresh:
        _new_hist = db.get_scorer_history()
        with _scorer_history_lock:
            _scorer_history.update(_new_hist)
            _local_history = dict(_scorer_history)

    _batch_opps: list[Opportunity] = []
    _batch_start = time.time()

    for borrower in candidates:

        # Drop remaining candidates if batch has been processing too long.
        # Each candidate takes ~150ms (simulate_profit + calldata encoding + presign).
        # A batch of 15 candidates takes ~2.2s — by candidate #15, detect→decision=2.2s.
        # Limit: 1s from when the HF_BATCH was detected. Candidates are sorted by HF
        # closeness (freshest first), so we always process the most urgent ones first.
        if detected_at > 0 and (time.time() - detected_at) > _batch_ttl:
            break

        if is_executing(borrower):
            continue

        pos = get_borrower_position(asset, borrower)

        if not pos or pos.liq_price <= 0:
            continue

        debt_usd          = get_live_debt_usd(pos)
        pos.debt_amount   = debt_usd
        liq_bonus         = pos.liq_bonus
        collateral_symbol = asset
        debt_symbol       = pos.debt_symbol
        collateral_asset  = pos.collateral_asset
        debt_asset        = pos.debt_asset

        if not debt_asset or not collateral_asset:
            continue

        # Same-asset pairs: HF price-инвариантен — ценовой decision-путь невалиден.
        # FIX-5.1: поддерживаемые пары (WETH/WETH и т.п.) стреляют sweeper-путём
        # sniper_loop (подтверждённый on-chain HF<1), decision их не трогает.
        if collateral_symbol == debt_symbol:
            continue

        # ── Size filters ─────────────────────────────────────────────────

        if debt_usd < MIN_DEBT_USD:
            continue
        # Corr-pairs exempt from SKIP_DEBT_USD: flash loan always capped at MAX_DEBT_USD ($2M)
        # regardless of position size. A $11.7M weETH position still uses only a $1M flash loan.
        if debt_usd > SKIP_DEBT_USD and not _is_corr_pair(collateral_symbol, debt_symbol):
            continue

        # ── Profit simulation ─────────────────────────────────────────────

        # FIX-AAVE-V33-DUST (2026-05-23): pass HF and collateral for close-factor logic.
        _coll_usd_dw = float(getattr(pos, "collateral_balance_usd", 0.0) or 0.0)
        _coll_tokens_dw = float(getattr(pos, "collateral_amount", 0.0) or 0.0)
        if _coll_usd_dw <= 0 and _coll_tokens_dw > 0 and pos.liq_price > 0:
            # Best-effort collateral USD: tokens × current spot
            from cache.price_cache import get_price as _gp_dw
            _spot_dw = _gp_dw(collateral_symbol) or 0.0
            if _spot_dw > 0:
                _coll_usd_dw = _coll_tokens_dw * _spot_dw
        _hf_dw = float(getattr(pos, "health_factor", 0.0) or 0.0)
        liq_pair = {
            "debt_balance_usd":      debt_usd,
            "liq_bonus":             liq_bonus,
            "collateral_symbol":     collateral_symbol,
            "debt_symbol":           debt_symbol,
            "health_factor":         _hf_dw if _hf_dw > 0 else None,
            "collateral_balance_usd": _coll_usd_dw if _coll_usd_dw > 0 else None,
        }

        result = simulate_profit(liq_pair)

        if result.get("pool_too_shallow"):
            # FIX-PROLIV-DIAG-9 (2026-05-23): per-borrower log throttle 5s.
            # При price burst decision_worker может крутиться несколько раз/сек
            # на одну позицию — лог дублируется и шумит. Логика skip не меняется.
            if _log_throttle.should_log("DECISION_SHALLOW", borrower):
                print(
                    f"[DECISION] SKIP pool_too_shallow: {borrower[:10]}... "
                    f"{collateral_symbol}/{debt_symbol} "
                    f"trade=${result['collateral_received_usd']:,.0f} "
                    f"pool_tvl=${result['pool_tvl_usd']:,.0f}"
                )
            continue

        # Select best swap route — may improve profit via lower fee (< 1ms, no RPC)
        route = _select_route(
            collateral_asset, collateral_symbol,
            debt_asset, debt_symbol,
            result["collateral_received_usd"],
        )

        expected_profit = result["expected_profit_usd"]
        pgr             = result["pgr"]

        # Adjust profit if router found a lower-fee route than config default
        if route["improved"]:
            fee_saving       = (route["base_fee_rate"] - route["fee_rate"]) * result["collateral_received_usd"]
            expected_profit += fee_saving
            pgr              = expected_profit / result["gas_cost_usd"] if result["gas_cost_usd"] > 0 else pgr
            print(
                f"[ROUTER] {collateral_symbol}/{debt_symbol} → {route['route_type']} "
                f"fee={route['fee_rate']:.4%} (config={route['base_fee_rate']:.4%}) "
                f"+${fee_saving:.2f}"
            )

        # Adaptive thresholds — lower during cascade events (pressure > $1M)
        thresholds     = _get_thresholds()
        eff_min_profit = thresholds["min_profit_usd"]
        eff_min_pgr    = thresholds["min_pgr"]

        if thresholds["cascade_mode"]:
            print(
                f"[ADAPTIVE] cascade mode active "
                f"(pressure=${thresholds['pressure_usd']:,.0f}) "
                f"→ min_profit=${eff_min_profit} min_pgr={eff_min_pgr}"
            ) if False else None  # log once, not per borrower (too noisy)

        if expected_profit < eff_min_profit:
            # Record for replay simulator — only when HF indicates real liquidatability
            price_now = event_price or get_price(collateral_symbol) or 0
            hf_now    = price_now / pos.liq_price if pos.liq_price > 0 else 0
            if hf_now < 1.0:  # P4: log only truly liquidatable positions
                print(
                    f"[DECISION] reject profit_too_low: {borrower[:10]}... "
                    f"{collateral_symbol}/{debt_symbol} "
                    f"HF={hf_now:.4f} profit=${expected_profit:.2f} < ${eff_min_profit:.2f}"
                )
            # БАГ-D6 fix: track all hf < 1.0 misses (not just < HF_EXECUTION_THRESHOLD)
            if hf_now < 1.0:
                _record_miss(
                    reason="profit_too_low",
                    borrower=borrower,
                    collateral_symbol=collateral_symbol,
                    debt_symbol=debt_symbol,
                    debt_usd=debt_usd,
                    hf=hf_now,
                    expected_profit=expected_profit,
                    pgr=pgr,
                    threshold_profit=eff_min_profit,
                    threshold_pgr=eff_min_pgr,
                )
            continue

        if pgr < eff_min_pgr:
            price_now = event_price or get_price(collateral_symbol) or 0
            hf_now    = price_now / pos.liq_price if pos.liq_price > 0 else 0
            if hf_now < 1.0:  # P4: log only truly liquidatable positions
                print(
                    f"[DECISION] reject pgr_too_low: {borrower[:10]}... "
                    f"{collateral_symbol}/{debt_symbol} "
                    f"HF={hf_now:.4f} pgr={pgr:.2f} < {eff_min_pgr:.2f} profit=${expected_profit:.2f}"
                )
            # БАГ-D6 fix: track all hf < 1.0 misses
            if hf_now < 1.0:
                _record_miss(
                    reason="pgr_too_low",
                    borrower=borrower,
                    collateral_symbol=collateral_symbol,
                    debt_symbol=debt_symbol,
                    debt_usd=debt_usd,
                    hf=hf_now,
                    expected_profit=expected_profit,
                    pgr=pgr,
                    threshold_profit=eff_min_profit,
                    threshold_pgr=eff_min_pgr,
                )
            continue

        # ── Score ─────────────────────────────────────────────────────────

        # Use event_price (captured in hf_worker at detection time) so that
        # brief dips which recover before this event is dequeued are still acted on.
        # Fall back to current cached price if event_price is unavailable.
        price = event_price or get_price(collateral_symbol) or 0
        hf    = price / pos.liq_price if pos.liq_price > 0 else 0

        # Aave only allows liquidation when HF < 1.0 on-chain.
        # Add HF_EXECUTION_THRESHOLD buffer (0.995): debt interest accrual can push
        # on-chain HF above 1.0 between our cache snapshot and tx landing, causing
        # HEALTH_FACTOR_NOT_BELOW_THRESHOLD reverts for borderline positions.
        if hf >= HF_EXECUTION_THRESHOLD:
            # Stage 6D: predictive queue — pre-build tx for approaching positions
            predictive_threshold = getattr(config, "PREDICTIVE_HF_THRESHOLD", 1.02)
            if hf < predictive_threshold and expected_profit >= MIN_PROFIT_USD:
                try:
                    _debt_info = DEBT_TOKENS.get(debt_asset, {})
                    _dec       = _debt_info.get("decimals", 18)
                    _dtc_usd   = result["debt_to_cover_usd"]
                    _dtc_wei   = _usd_to_wei(_dtc_usd, debt_symbol, _dec)
                    _mp_floor  = max(0.5, expected_profit * 0.10)
                    _mp_wei    = _usd_to_wei(_mp_floor, debt_symbol, _dec)
                    if _dtc_wei > 0:
                        _calldata = _adapters.get_adapter_for(pos).build_calldata(
                            result, borrower, collateral_asset, debt_asset,
                            _dtc_wei, route["swap_path"], _mp_wei,
                            collateral_symbol,
                        ).calldata
                        # Audit25 Fix-P3: attempt fusion calldata (atomic backrun) within 15ms.
                        # Same budget as regular path. Falls back to simple calldata silently.
                        if _build_fusion is not None:
                            try:
                                _t0_fusion = time.time()
                                _pred_fusion = _build_fusion(
                                    borrower=borrower,
                                    collateral_symbol=collateral_symbol,
                                    debt_symbol=debt_symbol,
                                    collateral_asset=collateral_asset,
                                    debt_asset=debt_asset,
                                    debt_to_cover_wei=_dtc_wei,
                                    swap_path=route["swap_path"],
                                    liq_profit_usd=expected_profit,
                                    min_profit_wei=_mp_wei,
                                    debt_decimals=_dec,
                                    simple_calldata=_calldata,
                                    liq_bonus=liq_bonus,
                                )
                                if (time.time() - _t0_fusion) < 0.015:
                                    _calldata = _pred_fusion.calldata
                            except Exception:
                                pass
                        _trigger  = pos.liq_price * (
                            1 + getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)
                        )
                        # Audit25 Fix-P6: score from actual profit instead of hardcoded 80.
                        # Ensures high-profit entries survive queue eviction over low-profit ones.
                        _pred_score = int(min(95, 60 + min(expected_profit, 10_000) / 285))
                        _pred = PredictiveOpportunity(
                            borrower=borrower,
                            asset=asset,
                            collateral_asset=collateral_asset,
                            debt_asset=debt_asset,
                            collateral_symbol=collateral_symbol,
                            debt_symbol=debt_symbol,
                            expected_profit=expected_profit,
                            score=_pred_score,
                            debt_to_cover_wei=_dtc_wei,
                            debt_to_cover_usd=_dtc_usd,
                            swap_path=route["swap_path"],
                            prepared_calldata=_calldata,
                            trigger_price=_trigger,
                            liq_price=pos.liq_price,
                            liq_bonus=liq_bonus,
                            min_profit_wei=_mp_wei,
                        )
                        _predictive_add(_pred)
                        # Audit25 Fix-P2: presign predictive calldata so sniper_loop gets
                        # 0ms sign on fire (not 8ms live sign). decision_worker is not in
                        # the hot path — signing here costs nothing at creation time.
                        if getattr(config, "PREDICTIVE_PRESIGN_ENABLED", True):
                            _try_presign(borrower, _calldata, GAS_MULTIPLIER_ATTACK)
                except Exception as _pe:
                    pass  # never block main loop on predictive build error
            continue

        attack_mode = hf < HF_ATTACK_THRESHOLD

        # Remove from _attack_mode_active when HF recovers above threshold
        # so re-entry is logged and counted correctly on the next dip.
        with _attack_mode_lock:
            if not attack_mode and borrower in _attack_mode_active:
                _attack_mode_active.discard(borrower)

        # ── TTL (Time-To-Liquidation) ─────────────────────────────────────
        # Compute velocity from Chainlink price history and estimate ETA.
        # If ETA < 3s → force attack_mode even if HF is still above threshold.
        ttl_data = compute_ttl(
            current_price=price,
            liq_price=pos.liq_price,
            price_history=get_price_history(collateral_symbol),
        )
        eta_sec = ttl_data["eta_sec"]

        if not attack_mode and classify_eta(eta_sec) == "imminent":
            attack_mode = True
            print(
                f"[TTL] {collateral_symbol} {borrower[:10]}... "
                f"ETA={eta_sec:.1f}s v={ttl_data['velocity']:.3f}$/s → forced ATTACK"
            )

        score_data = calculate_score(
            hf=hf,
            expected_profit_usd=expected_profit,
            pgr=pgr,
            collateral_symbol=collateral_symbol,
            avg_ttc_sec=_local_history["avg_ttc_sec"],
            revert_rate=_local_history["revert_rate"],
            n_samples=_local_history["n_samples"],
            eta_sec=eta_sec if eta_sec != float("inf") else None,
        )

        total_score = score_data["total_score"]
        action      = score_data["action"]

        if action == "ignore":
            # БАГ-D5 fix: record scorer rejections in replay stats for liquidatable positions
            if hf < 1.0:
                _record_miss(
                    reason="score_too_low",
                    borrower=borrower,
                    collateral_symbol=collateral_symbol,
                    debt_symbol=debt_symbol,
                    debt_usd=debt_usd,
                    hf=hf,
                    expected_profit=expected_profit,
                    pgr=pgr,
                    threshold_profit=eff_min_profit,
                    threshold_pgr=eff_min_pgr,
                )
            continue

        # ── Cluster boost (Stage 7) ───────────────────────────────────────
        # Positions in large liquidation clusters get a score boost.
        # Cascade events clear multiple positions at once — prioritize them.
        _cs = _cluster_size(asset, borrower, price)
        if _cs >= 5:
            _boost = 8
        elif _cs >= 3:
            _boost = 5
        else:
            _boost = 0
        if _boost:
            total_score = min(100.0, total_score + _boost)
            print(
                f"[RADAR] cluster boost +{_boost} → score={total_score:.0f} "
                f"({borrower[:10]}... cluster={_cs} pos)"
            )

        # ── HF velocity boost (Stage 14) ─────────────────────────────────
        # Positions with fast-declining HF get a score boost.
        # Imminent velocity (<-0.01 ΔHF/s): +15; Warning (<-0.005): +7
        _vel_boost = _hf_velocity_boost(borrower)
        if _vel_boost > 0:
            total_score = min(100.0, total_score + _vel_boost)
            print(
                f"[HF_VEL] velocity boost +{_vel_boost:.0f} → score={total_score:.0f} "
                f"({borrower[:10]}...)"
            )

        # ── Build execution params ────────────────────────────────────────

        debt_to_cover_usd = result["debt_to_cover_usd"]
        debt_info         = DEBT_TOKENS.get(debt_asset, {})
        debt_decimals     = debt_info.get("decimals", 18)

        debt_to_cover_wei = _usd_to_wei(debt_to_cover_usd, debt_symbol, debt_decimals)

        if debt_to_cover_wei == 0:
            continue

        swap_path      = route["swap_path"]
        _mp_floor      = max(0.5, expected_profit * 0.10)
        min_profit_wei = _usd_to_wei(_mp_floor, debt_symbol, debt_decimals)

        # ── Pre-encode calldata (pure Python, no RPC — moves ABI encoding out of hot path) ──

        _lc = _adapters.get_adapter_for(pos).build_calldata(
            result, borrower, collateral_asset, debt_asset,
            debt_to_cover_wei, swap_path, min_profit_wei,
            collateral_symbol,
        )
        calldata, atoken_calldata = _lc.calldata, _lc.atoken_calldata

        # ── Audit10: Opportunity Fusion — liq + backrun + oracle gap ──────────
        # Replaces direct atomic_backrun_builder call.
        # Adds oracle cross-pool spread check (pure cache, zero RPC).
        # Has latency guard: if build > 15ms → simple calldata already set.
        if _build_fusion is not None:
            try:
                _fusion = _build_fusion(
                    borrower=borrower,
                    collateral_symbol=collateral_symbol,
                    debt_symbol=debt_symbol,
                    collateral_asset=collateral_asset,
                    debt_asset=debt_asset,
                    debt_to_cover_wei=debt_to_cover_wei,
                    swap_path=swap_path,
                    liq_profit_usd=expected_profit,
                    min_profit_wei=min_profit_wei,
                    debt_decimals=debt_decimals,
                    simple_calldata=calldata,
                    liq_bonus=liq_bonus,
                )
                calldata = _fusion.calldata
                # Total profit: liq + backrun + oracle gap contribution
                _total_profit = _fusion.total_profit_usd
                # БАГ-D1 fix: propagate fusion total_profit to expected_profit so DB,
                # TG notification, and Opportunity reflect actual combined profit.
                if _total_profit > expected_profit:
                    expected_profit = _total_profit
                    pgr = expected_profit / result["gas_cost_usd"] if result["gas_cost_usd"] > 0 else pgr
                if _fusion.fusion_type != "simple" or _fusion.oracle_gap_profit_usd > 0:
                    print(
                        f"[DECISION] {borrower[:10]}… {_fusion.fusion_type} "
                        f"liq=${result['expected_profit_usd']:.1f} "
                        f"backrun=+${_fusion.backrun_profit_usd:.1f} "
                        f"gap=+${_fusion.oracle_gap_profit_usd:.1f} "
                        f"total=${_total_profit:.1f} "
                        f"build={_fusion.build_time_ms:.1f}ms"
                    )
            except Exception:
                pass  # always fall back to simple calldata

        # ── Stage 17: Pre-sign tx in attack mode (nonce window N, N+1) ──────
        # Sign BEFORE creating Opportunity so presigned bytes are in cache
        # by the time execution_worker picks this opp from fast_lane_queue.
        # Falls back to live signing gracefully (no correctness risk).
        _svr_mul = GAS_MULTIPLIER_ATTACK
        if attack_mode and getattr(config, "SVR_ENABLED", True):
            from services.svr_auction_monitor import is_high_svr_activity as _is_high_svr, record_boost_triggered as _rec_boost
            if _is_high_svr(collateral_symbol):
                _svr_mul = config.SVR_GAS_BOOST
                _rec_boost(collateral_symbol)
                logger.info(
                    "[SVR_BOOST] gas boost TRIGGERED: asset=%s mul=%.2f normal=%.2f borrower=%.10s",
                    collateral_symbol, _svr_mul, GAS_MULTIPLIER_ATTACK, borrower,
                )
                try:
                    from tg import notifier as _tg_svr
                    _tg_svr.notify_svr_boost_activated(collateral_symbol, _svr_mul)
                except Exception:
                    pass
        if attack_mode:
            _try_presign(borrower, calldata, _svr_mul)

        # ── Persist opportunity (skip in attack mode — DB write adds latency) ──

        if attack_mode:
            opp_id = None
        else:
            opp_id = db.insert_opportunity({
                "borrower":            borrower,
                "collateral_symbol":   collateral_symbol,
                "debt_symbol":         debt_symbol,
                "debt_to_cover_usd":   debt_to_cover_usd,
                "expected_profit_usd": expected_profit,
                "pgr":                 pgr,
                "score":               int(total_score),
                "liq_bonus":           liq_bonus,
                "eth_price_usd":       get_price("WETH"),
                "gas_price_gwei":      get_gas_price(),
            })

        # P1: skip on-chain pre-check when triggered by Chainlink AnswerUpdated (WS).
        # AnswerUpdated = Aave already read the new price in same block → pre-check
        # will confirm HF < 1.0. Skip for ALL positions detected below 1.0 because:
        # - Threshold was 0.995 but all real positions fire at hf=0.996-0.999 (never hit 0.995)
        # - Multi-collateral discrepancy means pre-check may return 1.01-1.03 even when
        #   the triggered collateral pair IS below 1.0; chainlink_ws means oracle IS live
        # - TX may still revert (multi-collateral case), but minProfit guard protects capital
        skip_precheck = (
            event_source == "chainlink_ws"
            and attack_mode
            and hf < 1.0
        )

        opportunity = Opportunity(
            borrower=borrower,
            score=int(total_score),
            expected_profit=expected_profit,
            collateral_asset=collateral_asset,
            collateral_symbol=collateral_symbol,
            debt_asset=debt_asset,
            debt_symbol=debt_symbol,
            debt_to_cover_usd=debt_to_cover_usd,
            debt_to_cover_wei=debt_to_cover_wei,
            liq_bonus=liq_bonus,
            swap_path=swap_path,
            min_profit_wei=min_profit_wei,
            calldata=calldata,
            atoken_calldata=atoken_calldata,
            opp_id=opp_id,
            attack_mode=attack_mode,
            detected_at=detected_at,
            skip_precheck=skip_precheck,
        )

        # Stage 12: emit RAW_OPPORTUNITY for UOE analytics/stats
        # Skip in attack mode — latency > analytics value in hot path
        if not attack_mode and _make_raw_opp is not None:
            try:
                _raw_opp = _make_raw_opp(opportunity)
                _publish({"type": RAW_OPPORTUNITY, "opportunity": _raw_opp})
            except Exception:
                pass

        # ── Update Position pre-computed fields for sniper_loop ──────────
        # Sniper_loop reads these directly — no queue hop, no event_bus.
        # This provides real-time data if breakdown_worker's pre-compute is stale.
        if hf < 1.0:
            try:
                # Этап 1.1: мутация живой Position — через единый сеттер.
                from cache.position_cache import apply_update as _pos_apply_dw
                _pos_apply_dw(
                    pos, _stream="pos_precompute",
                    pre_profit=expected_profit,
                    pre_calldata=calldata,
                    pre_swap_path=swap_path,
                    pre_dtc_wei=debt_to_cover_wei,
                    pre_mp_wei=min_profit_wei,
                    pre_gas_mul=_svr_mul if attack_mode else config.GAS_MULTIPLIER_NORMAL,
                    pre_computed_at=time.time(),
                )
            except AttributeError:
                pass  # old Position without pre_* slots — skip gracefully

        _batch_opps.append(opportunity)

        # ── Auto-sniper / Telegram alert ──────────────────────────────────
        # Only trigger for positions in attack window (HF < HF_ATTACK_THRESHOLD).
        # Auto-add: profit ≥ SNIPER_AUTO_PROFIT_USD → silent add + notify.
        # Alert:    profit ≥ SNIPER_ALERT_PROFIT_USD, HF ≥ 1.0 → ask user YES/NO.
        #   HF < 1.0 guard: position already liquidatable → execution is in fast_lane,
        #   asking YES/NO is useless (position liquidated or recovered before user replies).
        if hf < HF_ATTACK_THRESHOLD:
            if expected_profit >= SNIPER_AUTO_PROFIT_USD:
                if _sniper_cache.add_target(borrower):  # True = newly added
                    print(
                        f"[DECISION] auto-sniper: {borrower} added "
                        f"(profit=${expected_profit:.0f} ≥ ${SNIPER_AUTO_PROFIT_USD:.0f})"
                    )
                    if _tg:
                        _tg.notify_sniper_auto_added(borrower, expected_profit, hf)
            elif expected_profit >= SNIPER_ALERT_PROFIT_USD and hf >= 1.0:
                # Bug 3 fix: skip YES/NO alert for already-liquidatable positions.
                # BUG-64-3: prune stale entries so dict doesn't grow unbounded over 7 days.
                _now_t = time.time()
                with _sniper_alerted_lock:
                    if len(_sniper_alerted) > 200:
                        _cutoff = _now_t - 3600  # keep only last 1h entries
                        _to_keep = {k: v for k, v in _sniper_alerted.items() if v > _cutoff}
                        _sniper_alerted.clear()
                        _sniper_alerted.update(_to_keep)
                    last_alert = _sniper_alerted.get(borrower, 0.0)
                    _should_alert = (_now_t - last_alert > 600)  # cooldown 10 min per borrower
                    if _should_alert:
                        _sniper_alerted[borrower] = _now_t
                if _should_alert:
                    if TELEGRAM_ALLOWED_USER_IDS:
                        from tg.state import set_sniper_pending
                        set_sniper_pending(TELEGRAM_ALLOWED_USER_IDS[0], borrower)
                    if _tg:
                        _tg.notify_sniper_alert(
                            borrower, expected_profit, hf,
                            debt_usd, collateral_symbol, debt_symbol,
                        )

        # Fire-and-forget Telegram notification (non-blocking via queue).
        # Bug 4 fix: bypass 10s rate limit for already-liquidatable positions (HF < 1.0)
        # so user always sees the opportunity notification even if another borrower
        # fired within the last 10 seconds.
        if _tg:
            _tg.notify_liquidation_found(
                borrower=borrower,
                hf=hf,
                profit_usd=expected_profit,
                debt_usd=debt_usd,
                collateral_symbol=collateral_symbol,
                debt_symbol=debt_symbol,
                force=(hf < 1.0),
            )

        dist_pct = (1 - hf) * 100
        if attack_mode:
            _newly_added = False
            with _attack_mode_lock:
                if borrower not in _attack_mode_active:
                    _attack_mode_active.add(borrower)
                    _newly_added = True
            if _newly_added:
                with _attack_count_lock:
                    _attack_count += 1
                print(
                    f"[DECISION] [ATTACK] {borrower} "
                    f"{collateral_symbol}/{debt_symbol} "
                    f"HF={hf:.4f} ({dist_pct:+.1f}%) score={int(total_score)} "
                    f"cover=${debt_to_cover_usd:.0f} profit=${expected_profit:.2f} pgr={pgr:.1f}"
                )
        else:
            print(
                f"[DECISION] {borrower} "
                f"{collateral_symbol}/{debt_symbol} "
                f"HF={hf:.4f} ({dist_pct:+.1f}%) score={int(total_score)} "
                f"cover=${debt_to_cover_usd:.0f} profit=${expected_profit:.2f} pgr={pgr:.1f}"
            )

    # opportunity_queue / bundle_queue removed: OPPORTUNITY_QUEUE_ENABLED=False,
    # execution_worker is dormant, sniper_loop is the sole executor.


def decision_worker():
    """Dispatches HF_BATCH events to a 4-worker ThreadPoolExecutor.

    With 4 concurrent pool workers, up to 4 asset batches (e.g. WETH + WBTC +
    ARB + wstETH) process simultaneously. With 2 workers, a 3-asset cascade left
    the 3rd asset waiting in the event_bus queue past the 1s TTL → skip stale.
    All shared state (_attack_mode_active, _sniper_alerted, _scorer_history) uses
    locks — safe for any N concurrent workers.
    """
    from concurrent.futures import ThreadPoolExecutor

    queue = subscribe(HF_BATCH)
    _pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="decision")

    while True:
        event = queue.get()
        _health.heartbeat("decision_worker")
        _pool.submit(_process_hf_batch, event)


def hf_cross_worker():
    """
    Stage 9: HF Cross Liquidation Engine consumer.

    Subscribes to HF_CROSS events — borrowers whose HF just crossed below 1.0.
    Bypasses HF_ATTACK_WINDOW check: position is forced into opportunity_queue
    regardless of normal attack window gating.
    Applies HF_CROSS_SCORE_BONUS (+15) to prioritize these opportunities.
    """
    # BUG-FIX: without this declaration _attack_count += 1 at line ~1033 raises
    # UnboundLocalError (Python treats it as local), killing the thread silently.
    global _attack_count

    queue = subscribe(HF_CROSS)

    while True:
      try:

        event = queue.get()

        # F5 (WARM P0 #5): heartbeat per processed event so /workers + supervisor can detect
        # silent death (the F3 return-bug / a NameError outside try terminated this thread).
        _health.heartbeat("hf_cross")

        borrower  = event["borrower"]
        asset     = event["asset"]
        hf        = event["hf"]
        price     = event["price"]
        prev_hf   = event.get("prev_hf", 0.0)
        detected_at = event.get("timestamp", time.time())

        # Drop stale events — during a burst (10+ simultaneous HF_CROSS),
        # hf_cross_worker processes serially and the queue backs up. An event
        # that has been waiting > 1s is almost certainly already handled by a
        # competitor; creating an opportunity from it wastes execution-worker capacity.
        _event_age = time.time() - detected_at
        _hf_cross_event_ttl = getattr(config, "HF_CROSS_EVENT_TTL_SEC", 1.0)
        if _event_age > _hf_cross_event_ttl:
            print(
                f"[HF_CROSS] skip {borrower[:10]}...: stale event "
                f"age={_event_age*1000:.0f}ms > {_hf_cross_event_ttl*1000:.0f}ms TTL"
            )
            continue

        if is_executing(borrower):
            continue

        pos = _resolve_hf_cross_position(event)

        if not pos or pos.liq_price <= 0:
            continue

        debt_usd          = get_live_debt_usd(pos)
        pos.debt_amount   = debt_usd
        liq_bonus         = pos.liq_bonus
        collateral_symbol = pos.collateral_symbol or asset
        debt_symbol       = pos.debt_symbol
        collateral_asset  = pos.collateral_asset
        debt_asset        = pos.debt_asset

        if not debt_asset or not collateral_asset:
            continue

        # FIX-5.1: same-asset — sweeper-only (см. комментарий в scan-ветке выше).
        if collateral_symbol == debt_symbol:
            continue

        if debt_usd < MIN_DEBT_USD:
            continue
        if debt_usd > SKIP_DEBT_USD and not _is_corr_pair(collateral_symbol, debt_symbol):
            continue

        # ── Profit simulation ──────────────────────────────────────────────────

        # FIX-AAVE-V33-DUST (2026-05-23): pass HF and collateral for close-factor logic.
        _coll_usd_hc = float(getattr(pos, "collateral_balance_usd", 0.0) or 0.0)
        _coll_tokens_hc = float(getattr(pos, "collateral_amount", 0.0) or 0.0)
        if _coll_usd_hc <= 0 and _coll_tokens_hc > 0 and pos.liq_price > 0:
            from cache.price_cache import get_price as _gp_hc
            _spot_hc = _gp_hc(collateral_symbol) or 0.0
            if _spot_hc > 0:
                _coll_usd_hc = _coll_tokens_hc * _spot_hc
        _hf_hc = float(getattr(pos, "health_factor", 0.0) or 0.0)
        liq_pair = {
            "debt_balance_usd":      debt_usd,
            "liq_bonus":             liq_bonus,
            "collateral_symbol":     collateral_symbol,
            "debt_symbol":           debt_symbol,
            "health_factor":         _hf_hc if _hf_hc > 0 else None,
            "collateral_balance_usd": _coll_usd_hc if _coll_usd_hc > 0 else None,
        }

        result = simulate_profit(liq_pair)

        if result.get("pool_too_shallow"):
            # FIX-PROLIV-DIAG-9 (2026-05-23): per-borrower log throttle 5s — см. fn выше.
            if _log_throttle.should_log("DECISION_SHALLOW_HF", borrower):
                print(
                    f"[DECISION] SKIP pool_too_shallow (hf_cross): {borrower[:10]}... "
                    f"{collateral_symbol}/{debt_symbol} "
                    f"trade=${result['collateral_received_usd']:,.0f} "
                    f"pool_tvl=${result['pool_tvl_usd']:,.0f}"
                )
            continue

        route = _select_route(
            collateral_asset, collateral_symbol,
            debt_asset, debt_symbol,
            result["collateral_received_usd"],
        )

        expected_profit = result["expected_profit_usd"]
        pgr             = result["pgr"]

        if route["improved"]:
            fee_saving       = (route["base_fee_rate"] - route["fee_rate"]) * result["collateral_received_usd"]
            expected_profit += fee_saving
            pgr              = expected_profit / result["gas_cost_usd"] if result["gas_cost_usd"] > 0 else pgr

        # HF_CROSS: position has already crossed 1.0 — use adaptive threshold
        # (same as main decision_worker path) so cascade mode filters are respected.
        # БАГ-D2 fix: was `expected_profit < 0` — now consistent with main path.
        _hf_cross_thresholds = _get_thresholds()
        if expected_profit < _hf_cross_thresholds["min_profit_usd"]:
            _record_miss(
                reason="profit_too_low",
                borrower=borrower,
                collateral_symbol=collateral_symbol,
                debt_symbol=debt_symbol,
                debt_usd=debt_usd,
                hf=hf,
                expected_profit=expected_profit,
                pgr=pgr,
                threshold_profit=_hf_cross_thresholds["min_profit_usd"],
                threshold_pgr=_hf_cross_thresholds["min_pgr"],
            )
            continue
        # Audit41 BUG-C1: pgr filter — consistent with main decision_worker path
        if pgr < _hf_cross_thresholds["min_pgr"]:
            _record_miss(
                reason="pgr_too_low",
                borrower=borrower,
                collateral_symbol=collateral_symbol,
                debt_symbol=debt_symbol,
                debt_usd=debt_usd,
                hf=hf,
                expected_profit=expected_profit,
                pgr=pgr,
                threshold_profit=_hf_cross_thresholds["min_profit_usd"],
                threshold_pgr=_hf_cross_thresholds["min_pgr"],
            )
            continue

        # ── Score + HF_CROSS bonus ─────────────────────────────────────────────

        # Audit41 BUG-C9: eta_sec=0.0 — HF_CROSS means position is liquidatable NOW
        score_data = calculate_score(
            hf=hf,
            expected_profit_usd=expected_profit,
            pgr=pgr,
            collateral_symbol=collateral_symbol,
            eta_sec=0.0,
        )

        # Audit41 BUG-C3: respect scorer action — bypass only if bonus lifts score above threshold
        if score_data.get("action") == "ignore" and (score_data["total_score"] + config.HF_CROSS_SCORE_BONUS) < 60:
            continue

        total_score = min(100.0, score_data["total_score"] + config.HF_CROSS_SCORE_BONUS)

        # Audit41 BUG-C7: velocity boost — same as main path
        _vel_boost = _hf_velocity_boost(borrower)
        if _vel_boost > 0:
            total_score = min(100.0, total_score + _vel_boost)

        # Audit41 BUG-C8: cluster boost — prioritize during cascade events
        _cs = _cluster_size(asset, borrower, price)
        _cb = 8 if _cs >= 5 else (5 if _cs >= 3 else 0)
        if _cb:
            total_score = min(100.0, total_score + _cb)

        # ── Build execution params ─────────────────────────────────────────────

        debt_to_cover_usd = result["debt_to_cover_usd"]
        debt_info         = DEBT_TOKENS.get(debt_asset, {})
        debt_decimals     = debt_info.get("decimals", 18)

        debt_to_cover_wei = _usd_to_wei(debt_to_cover_usd, debt_symbol, debt_decimals)

        if debt_to_cover_wei == 0:
            continue

        swap_path      = route["swap_path"]
        _mp_floor      = max(0.5, expected_profit * 0.10)
        min_profit_wei = _usd_to_wei(_mp_floor, debt_symbol, debt_decimals)

        _lc = _adapters.get_adapter_for(pos).build_calldata(
            result, borrower, collateral_asset, debt_asset,
            debt_to_cover_wei, swap_path, min_profit_wei,
            collateral_symbol,
        )
        calldata, atoken_calldata = _lc.calldata, _lc.atoken_calldata

        # Audit10: Opportunity Fusion — same as HF_BATCH path
        if _build_fusion is not None:
            try:
                _fusion = _build_fusion(
                    borrower=borrower,
                    collateral_symbol=collateral_symbol,
                    debt_symbol=debt_symbol,
                    collateral_asset=collateral_asset,
                    debt_asset=debt_asset,
                    debt_to_cover_wei=debt_to_cover_wei,
                    swap_path=swap_path,
                    liq_profit_usd=expected_profit,
                    min_profit_wei=min_profit_wei,
                    debt_decimals=debt_decimals,
                    simple_calldata=calldata,
                    liq_bonus=liq_bonus,
                )
                calldata = _fusion.calldata
                # БАГ-D1 fix: propagate fusion total_profit to expected_profit
                if _fusion.total_profit_usd > expected_profit:
                    expected_profit = _fusion.total_profit_usd
                    pgr = expected_profit / result["gas_cost_usd"] if result["gas_cost_usd"] > 0 else pgr
                if _fusion.fusion_type != "simple" or _fusion.oracle_gap_profit_usd > 0:
                    print(
                        f"[DECISION] {borrower[:10]}… HF_CROSS {_fusion.fusion_type} "
                        f"backrun=+${_fusion.backrun_profit_usd:.1f} "
                        f"gap=+${_fusion.oracle_gap_profit_usd:.1f} "
                        f"total=${_fusion.total_profit_usd:.1f}"
                    )
            except Exception:
                pass

        opportunity = Opportunity(
            borrower=borrower,
            score=int(total_score),
            expected_profit=expected_profit,
            collateral_asset=collateral_asset,
            collateral_symbol=collateral_symbol,
            debt_asset=debt_asset,
            debt_symbol=debt_symbol,
            debt_to_cover_usd=debt_to_cover_usd,
            debt_to_cover_wei=debt_to_cover_wei,
            liq_bonus=liq_bonus,
            swap_path=swap_path,
            min_profit_wei=min_profit_wei,
            calldata=calldata,
            atoken_calldata=atoken_calldata,
            opp_id=None,          # skip DB write — always attack mode
            attack_mode=True,     # HF crossed 1.0 → treat as attack
            detected_at=detected_at,
            skip_precheck=True,   # Audit41 BUG-C2: oracle-triggered + hf<1.0 → skip getUserAccountData (-120ms)
        )

        # Stage 17: pre-sign before queuing (fast lane picks up immediately)
        _svr_mul_cross = GAS_MULTIPLIER_ATTACK
        if getattr(config, "SVR_ENABLED", True):
            from services.svr_auction_monitor import is_high_svr_activity as _is_high_svr_c, record_boost_triggered as _rec_boost_c
            if _is_high_svr_c(asset):
                _svr_mul_cross = config.SVR_GAS_BOOST
                _rec_boost_c(asset)
                logger.info(
                    "[SVR_BOOST] gas boost TRIGGERED (HF_CROSS): asset=%s mul=%.2f normal=%.2f borrower=%.10s",
                    asset, _svr_mul_cross, GAS_MULTIPLIER_ATTACK, borrower,
                )
                try:
                    from tg import notifier as _tg_svr_c
                    _tg_svr_c.notify_svr_boost_activated(asset, _svr_mul_cross)
                except Exception:
                    pass
        _try_presign(borrower, calldata, _svr_mul_cross)

        # Update Position pre-computed fields for sniper_loop
        try:
            # Этап 1.1: мутация живой Position — через единый сеттер.
            from cache.position_cache import apply_update as _pos_apply_dwc
            _pos_apply_dwc(
                pos, _stream="pos_precompute",
                pre_profit=expected_profit,
                pre_calldata=calldata,
                pre_swap_path=swap_path,
                pre_dtc_wei=debt_to_cover_wei,
                pre_mp_wei=min_profit_wei,
                pre_gas_mul=_svr_mul_cross,
                pre_computed_at=time.time(),
            )
        except AttributeError:
            pass

        # Stage 17: HF_CROSS always means HF < 1.0 — use fast lane (backup for sniper_loop)
        # P2 #6 (2026-05-30): the else-branch pushed into opportunity_queue, which no live
        # consumer reads (execution_worker dormant; sniper_loop reads liquidation_index, not
        # this queue). Gate it so we don't grow a write-only queue. sniper_loop already covers
        # HF_CROSS borrowers via watchlist/liquidation_index.
        # sniper_loop covers HF_CROSS borrowers via watchlist; queues are dormant.

        # Audit41 BUG-C6: count HF_CROSS attack events for TG stats
        with _attack_count_lock:
            _attack_count += 1

        dist_pct = (1.0 - hf) * 100
        # Audit41 BUG-C4: TG notification — HF_CROSS = most urgent opportunities (force=True bypasses cooldown)
        if _tg:
            _tg.notify_liquidation_found(
                borrower=borrower,
                hf=hf,
                profit_usd=expected_profit,
                debt_usd=debt_usd,
                collateral_symbol=collateral_symbol,
                debt_symbol=debt_symbol,
                force=True,
            )
        print(
            f"[HF_CROSS] {borrower[:10]}... {collateral_symbol}/{debt_symbol} "
            f"hf={hf:.4f} ({dist_pct:+.1f}%) prev={prev_hf:.4f} "
            f"score={int(total_score)} profit=${expected_profit:.2f}"
        )

      except Exception as _exc:
        import traceback
        print(f"[HF_CROSS] unhandled exception (thread stays alive): {_exc}")
        traceback.print_exc()


