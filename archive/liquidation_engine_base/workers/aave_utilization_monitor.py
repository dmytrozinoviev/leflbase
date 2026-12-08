"""
Aave Utilization Monitor — Strategy 9.

Polls Aave V3 Data Provider every UTILIZATION_POLL_SEC seconds for reserve
utilization of all collateral assets via a single Multicall3 batch.

Three actions:
  util >= UTILIZATION_PROACTIVE_BLOCK_THRESHOLD (99.5%):
      → set_asset_pool_exhausted() BEFORE any TX is sent (saves gas)
      → TG alert

  util > UTILIZATION_WARN_THRESHOLD (95%):
      → TG warning, flash loan risk rising

  util < UTILIZATION_UNBLOCK_THRESHOLD (90%) sustained 120s:
      → clear_asset_pool_exhausted() if active (early unblock instead of full 6h)
      → TG "pool recovered" alert
"""

import time

from web3 import Web3
from eth_abi import decode as _abi_decode

import config
from config import (
    AAVE_DATA_PROVIDER,
    COLLATERAL_BY_SYMBOL,
    MULTICALL_ADDRESS,
    UTILIZATION_MONITOR_ENABLED,
    UTILIZATION_POLL_SEC,
    UTILIZATION_WARN_THRESHOLD,
    UTILIZATION_PROACTIVE_BLOCK_THRESHOLD,
    UTILIZATION_UNBLOCK_THRESHOLD,
    AVAILABILITY_GATE_ENABLED,
)
from services.receipt_collector import (
    get_asset_pool_exhausted,
    set_asset_pool_exhausted,
    clear_asset_pool_exhausted,
    get_asset_reactive_set_at,
)
from services.rpc_cold_pool import acquire_cold_slot
from cache import availability_cache
from core.kill_switch import KILL_EVENT
import tg.notifier as _tg
import services.worker_health_monitor as _health

_MONITORED_ASSETS = [
    "WETH", "WBTC", "wstETH", "ARB", "LINK", "rETH", "weETH", "tBTC", "AAVE",
]

_POOL_EXHAUSTED_COOLDOWN = 6 * 3600.0   # must match receipt_collector constant
_WARN_COOLDOWN_SEC       = 300           # throttle TG warnings per asset

# Per-asset state
_utilization_cache:    dict[str, float] = {}  # symbol → last utilization (0.0–1.0)
_last_warn_ts:         dict[str, float] = {}  # symbol → last TG warning ts
_below_threshold_since: dict[str, float] = {} # symbol → ts when first below UNBLOCK_THRESHOLD

_UNBLOCK_HYSTERESIS_SEC = 120   # must stay < UNBLOCK_THRESHOLD for 2 min before unblocking

_GET_RESERVE_DATA_SELECTOR = Web3.keccak(text="getReserveData(address)")[:4]
_GET_RESERVE_TOKENS_SELECTOR = Web3.keccak(text="getReserveTokensAddresses(address)")[:4]
_BALANCE_OF_SELECTOR = Web3.keccak(text="balanceOf(address)")[:4]
_RESERVE_DATA_TYPES = (
    "uint256", "uint256", "uint256", "uint256", "uint256",
    "uint256", "uint256", "uint256", "uint256", "uint256", "uint256", "uint40",
)
_RESERVE_TOKENS_TYPES = ("address", "address", "address")  # aToken, stableDebt, variableDebt

# aToken address per symbol (resolved incrementally via getReserveTokensAddresses)
_atoken_by_symbol: dict[str, str] = {}
# WARM P1 #13: symbols we expect an aToken for. Used to drive incremental re-resolve
# so a PARTIAL first-poll failure (sub-call revert / short data / decode error) self-heals
# on a later poll instead of being frozen forever by the old "dict non-empty → stop" guard.
_EXPECTED_ATOKEN_SYMBOLS = [s for s in _MONITORED_ASSETS if COLLATERAL_BY_SYMBOL.get(s)]

_MULTICALL_ABI = [{
    "inputs": [{"components": [
        {"name": "target",       "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData",     "type": "bytes"},
    ], "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success",    "type": "bool"},
        {"name": "returnData", "type": "bytes"},
    ], "name": "", "type": "tuple[]"}],
    "stateMutability": "view",
    "type": "function",
}]


def _build_reserve_data_calldata(token_addr: str) -> bytes:
    from eth_abi import encode as _enc
    return _GET_RESERVE_DATA_SELECTOR + _enc(["address"], [Web3.to_checksum_address(token_addr)])


def _build_reserve_tokens_calldata(token_addr: str) -> bytes:
    from eth_abi import encode as _enc
    return _GET_RESERVE_TOKENS_SELECTOR + _enc(["address"], [Web3.to_checksum_address(token_addr)])


def _build_balance_of_calldata(holder_addr: str) -> bytes:
    from eth_abi import encode as _enc
    return _BALANCE_OF_SELECTOR + _enc(["address"], [Web3.to_checksum_address(holder_addr)])


def _resolve_atokens(w3: "Web3", mc, dp_addr: str) -> None:
    """Resolve aToken address per asset via getReserveTokensAddresses. WARM P1 #13:
    re-resolves any STILL-MISSING symbols so a partial RPC failure on the first poll
    self-heals on a later poll; exits immediately once all expected symbols are covered."""
    missing = [s for s in _EXPECTED_ATOKEN_SYMBOLS if s not in _atoken_by_symbol]
    if not missing:
        return
    calls = []
    index_map = []
    for sym in missing:                       # only the symbols we still need
        token_addr = COLLATERAL_BY_SYMBOL.get(sym)
        if not token_addr:
            continue
        calls.append({
            "target":       dp_addr,
            "allowFailure": True,
            "callData":     _build_reserve_tokens_calldata(token_addr),
        })
        index_map.append(sym)
    if not calls:
        return
    try:
        results = mc.functions.aggregate3(calls).call()
    except Exception as exc:
        print(f"[UTIL_MONITOR] aToken resolution failed: {exc}")
        return
    for i, (success, data) in enumerate(results):
        sym = index_map[i]
        if not success or len(data) < 32 * 3:
            continue
        try:
            decoded = _abi_decode(_RESERVE_TOKENS_TYPES, data)
            atoken = Web3.to_checksum_address(decoded[0])
            # WARM P1 #13: don't fix a zero-address (non-reserve symbol) as "valid" —
            # leave it in `missing` to retry, and avoid building balanceOf(0x0) downstream.
            if int(atoken, 16) == 0:
                continue
            _atoken_by_symbol[sym] = atoken
        except Exception:
            continue
    if _atoken_by_symbol:
        print(f"[UTIL_MONITOR] resolved {len(_atoken_by_symbol)}/{len(_EXPECTED_ATOKEN_SYMBOLS)} "
              f"aTokens: {list(_atoken_by_symbol.keys())}")


def _fetch_utilizations_and_availability() -> tuple[dict[str, float], dict[str, int]]:
    """
    Single Multicall3 batch → ({symbol: utilization_rate}, {symbol: availableLiquidity_raw}).

    availableLiquidity = IERC20(asset).balanceOf(aToken_address) — actual underlying
    liquid balance held by the aToken contract (what gets transferred on withdrawal).
    This is the correct field for size-aware liquidation gating, NOT `totalAToken − totalDebt`
    (which can include accruedToTreasury / unbacked accounting).
    """
    w3 = Web3(Web3.HTTPProvider(config.RPC_WARM, request_kwargs={"timeout": 10}))
    mc = w3.eth.contract(
        address=Web3.to_checksum_address(MULTICALL_ADDRESS),
        abi=_MULTICALL_ABI,
    )
    dp_addr = Web3.to_checksum_address(AAVE_DATA_PROVIDER)

    # WARM P1 #13: resolve until ALL expected symbols are covered (re-resolve on
    # partial failure). After full coverage _resolve_atokens returns immediately.
    if len(_atoken_by_symbol) < len(_EXPECTED_ATOKEN_SYMBOLS):
        _resolve_atokens(w3, mc, dp_addr)

    calls = []
    index_map = []        # symbol per call
    call_kind = []        # "rd" or "bal"
    for sym in _MONITORED_ASSETS:
        token_addr = COLLATERAL_BY_SYMBOL.get(sym)
        if not token_addr:
            continue
        # getReserveData(asset)
        calls.append({
            "target":       dp_addr,
            "allowFailure": True,
            "callData":     _build_reserve_data_calldata(token_addr),
        })
        index_map.append(sym)
        call_kind.append("rd")
        # IERC20(asset).balanceOf(aToken)
        atoken = _atoken_by_symbol.get(sym)
        if atoken:
            calls.append({
                "target":       Web3.to_checksum_address(token_addr),
                "allowFailure": True,
                "callData":     _build_balance_of_calldata(atoken),
            })
            index_map.append(sym)
            call_kind.append("bal")

    if not calls:
        return {}, {}

    acquire_cold_slot()
    try:
        results = mc.functions.aggregate3(calls).call()
    except Exception as exc:
        print(f"[UTIL_MONITOR] multicall error: {exc}")
        return {}, {}

    utils: dict[str, float] = {}
    avail: dict[str, int] = {}
    for i, (success, data) in enumerate(results):
        sym = index_map[i]
        kind = call_kind[i]
        if not success:
            continue
        try:
            if kind == "rd":
                if len(data) < 32 * 5:
                    continue
                decoded = _abi_decode(_RESERVE_DATA_TYPES, data)
                total_a = decoded[2]
                total_d = decoded[3] + decoded[4]
                utils[sym] = (total_d / total_a) if total_a > 0 else 0.0
            elif kind == "bal":
                if len(data) < 32:
                    continue
                avail[sym] = int.from_bytes(data[:32], "big")
        except Exception:
            continue

    return utils, avail


# Backwards-compat shim (kept in case other modules still import it).
def _fetch_utilizations() -> dict[str, float]:
    utils, _ = _fetch_utilizations_and_availability()
    return utils


def _handle(sym: str, util: float) -> None:
    now = time.time()
    exhausted = get_asset_pool_exhausted()

    if util >= UTILIZATION_PROACTIVE_BLOCK_THRESHOLD:
        _below_threshold_since.pop(sym, None)
        # 2026-05-04: when AVAILABILITY_GATE_ENABLED, proactive 6h block is replaced by
        # per-fire size-aware availableLiquidity check in sniper_loop. Skip set here so
        # we don't double-block. Reactive set via receipt_collector after real revert
        # remains intact as a safety net.
        if AVAILABILITY_GATE_ENABLED:
            return
        already = exhausted.get(sym, 0) > now
        if not already:
            set_asset_pool_exhausted(sym, now + _POOL_EXHAUSTED_COOLDOWN)
            print(
                f"[UTIL_MONITOR] {sym} util={util:.2%} ≥ "
                f"{UTILIZATION_PROACTIVE_BLOCK_THRESHOLD:.0%} → proactive 6h block"
            )
            try:
                _tg.send(
                    f"🔴 <b>{sym} reserve FULL — proactive block</b>\n"
                    f"Utilization: {util:.1%}\n"
                    f"All {sym}-collateral flash loans blocked 6h (no TX sent — gas saved)."
                )
            except Exception:
                pass

    elif util > UTILIZATION_WARN_THRESHOLD:
        _below_threshold_since.pop(sym, None)
        last_warn = _last_warn_ts.get(sym, 0)
        if now - last_warn >= _WARN_COOLDOWN_SEC:
            _last_warn_ts[sym] = now
            print(f"[UTIL_MONITOR] {sym} util={util:.2%} > {UTILIZATION_WARN_THRESHOLD:.0%} — flash risk")
            try:
                _tg.send(
                    f"⚠️ <b>{sym} high utilization</b>\n"
                    f"Utilization: {util:.1%} (warn threshold: {UTILIZATION_WARN_THRESHOLD:.0%})\n"
                    f"Flash loan risk rising."
                )
            except Exception:
                pass

    elif util < UTILIZATION_UNBLOCK_THRESHOLD:
        first_below = _below_threshold_since.get(sym)
        if first_below is None:
            _below_threshold_since[sym] = now
        elif now - first_below >= _UNBLOCK_HYSTERESIS_SEC:
            blocked_until = exhausted.get(sym, 0)
            if blocked_until > now:
                # 2026-05-04 Fix A — race protection.
                # If block was set REACTIVELY (after real pool_no_liquidity revert),
                # enforce a minimum hold time before allowing early unblock. Otherwise
                # transient spike → revert → block → util drops back to 0% → INSTANT
                # unblock → next price wake fires AGAIN → revert AGAIN. Loop wastes gas.
                _reactive_at = get_asset_reactive_set_at(sym)
                if _reactive_at is not None:
                    _hold_remaining = config.REACTIVE_BLOCK_MIN_HOLD_SEC - (now - _reactive_at)
                    if _hold_remaining > 0:
                        # Still within min hold — refuse to clear. Don't reset _below_threshold_since
                        # so next poll cycle continues counting and tries again after hold expires.
                        if int(now) % 60 == 0:  # log roughly every minute, not every poll
                            print(
                                f"[UTIL_MONITOR] {sym} util={util:.2%} ready to unblock but "
                                f"reactive block held: {_hold_remaining/60:.1f}min remaining "
                                f"(weETH/tBTC/rETH transient-spike protection)"
                            )
                        return
                remaining_h = (blocked_until - now) / 3600
                clear_asset_pool_exhausted(sym)
                _below_threshold_since.pop(sym, None)
                _last_warn_ts.pop(sym, None)
                print(
                    f"[UTIL_MONITOR] {sym} util={util:.2%} < "
                    f"{UTILIZATION_UNBLOCK_THRESHOLD:.0%} sustained {_UNBLOCK_HYSTERESIS_SEC}s "
                    f"→ early unblock ({remaining_h:.1f}h cleared)"
                )
                try:
                    _tg.send(
                        f"✅ <b>{sym} pool recovered — early unblock</b>\n"
                        f"Utilization: {util:.1%}\n"
                        f"Cleared {remaining_h:.1f}h of remaining 6h block.\n"
                        f"{sym}-collateral liquidations resumed."
                    )
                except Exception:
                    pass
            else:
                _below_threshold_since.pop(sym, None)
    else:
        # Between UNBLOCK_THRESHOLD and WARN_THRESHOLD — reset hysteresis timer
        _below_threshold_since.pop(sym, None)


def _poll_balancer_depth() -> None:
    """FIX-5 (2026-05-23): poll BALANCER_VAULT.balanceOf(debt_token) for debt tokens.

    Writes USD balance to cache.balancer_depth. profit_simulator reads it before deciding
    whether to use liquidateBalancerDebt (0% fee) or fall back to Aave FL (0.09%).
    """
    from cache.balancer_depth import update_balance as _update_bd
    from cache.price_cache import get_price as _get_p

    vault_addr = config.BALANCER_VAULT_ADDRESS
    debt_assets = config.BALANCER_LIQ_DEBT_V2_ASSETS
    if not vault_addr or not debt_assets:
        return

    from services.rpc_cold_pool import get_cold_w3, acquire_cold_slot
    acquire_cold_slot()
    w3 = get_cold_w3()
    mc = w3.eth.contract(address=MULTICALL_ADDRESS, abi=_MULTICALL_ABI)

    calls = []
    index_map = []
    for sym in debt_assets:
        # Map symbol → token address. DEBT_TOKENS is keyed by address; build reverse map.
        token_addr = None
        # Try COLLATERAL_BY_SYMBOL first (most debt tokens are also collateral)
        if sym in COLLATERAL_BY_SYMBOL:
            token_addr = COLLATERAL_BY_SYMBOL[sym]
        else:
            for _addr, _info in config.DEBT_TOKENS.items():
                if _info.get("symbol") == sym:
                    token_addr = _addr
                    break
        if not token_addr:
            continue
        calls.append({
            "target":       Web3.to_checksum_address(token_addr),
            "allowFailure": True,
            "callData":     _build_balance_of_calldata(vault_addr),
        })
        index_map.append((sym, token_addr))
    if not calls:
        return
    results = mc.functions.aggregate3(calls).call()
    for i, (success, data) in enumerate(results):
        sym, token_addr = index_map[i]
        if not success or len(data) < 32:
            continue
        raw = int.from_bytes(data[:32], "big")
        info = config.COLLATERAL_WHITELIST.get(token_addr) or config.DEBT_TOKENS.get(token_addr) or {}
        decimals = info.get("decimals", 18)
        amount = raw / (10 ** decimals)
        price = 1.0 if sym in config.STABLECOINS else (_get_p(sym) or 0.0)
        if price <= 0:
            continue
        usd_balance = amount * price
        _update_bd(sym, usd_balance)


def get_utilization(symbol: str) -> float | None:
    """Return last polled utilization for asset, or None if unavailable."""
    return _utilization_cache.get(symbol)


def aave_utilization_monitor():
    print("[UTIL_MONITOR] started")

    # First poll immediately so we have data before first liquidation attempt
    _first = True

    while not KILL_EVENT.is_set():
        if not _first:
            time.sleep(UTILIZATION_POLL_SEC)
        _first = False

        # F5 (WARM P0 #5): heartbeat at loop top — death freezes availability_cache /
        # balancer_depth feeding the size-aware 0% FL gate.
        _health.heartbeat("util_monitor")

        if not UTILIZATION_MONITOR_ENABLED:
            continue

        # GATE1 audit 2026-05-30 #7: time the Multicall fetch. Under RPC stress it can stretch
        # toward AVAILABILITY_MAX_AGE_SEC (30s), at which point sniper GATE 1 silently degrades to
        # the binary fallback. Warn (throttled) so this degradation is visible BEFORE a miss.
        _fetch_t0 = time.time()
        try:
            utils, avail = _fetch_utilizations_and_availability()
        except Exception as exc:
            print(f"[UTIL_MONITOR] poll error: {exc}")
            continue
        _fetch_dt = time.time() - _fetch_t0
        if _fetch_dt >= getattr(config, "AVAILABILITY_AGE_ALERT_SEC", 20.0):
            _now_w = time.time()
            _last_w = getattr(aave_utilization_monitor, "_slow_warn_ts", 0.0)
            if _now_w - _last_w >= _WARN_COOLDOWN_SEC:
                aave_utilization_monitor._slow_warn_ts = _now_w
                print(f"[UTIL_MONITOR] SLOW poll {_fetch_dt:.1f}s "
                      f"(≥{getattr(config, 'AVAILABILITY_AGE_ALERT_SEC', 20.0):.0f}s) — "
                      f"availability_cache aging, GATE 1 size-aware check near stale-fallback")
                try:
                    _tg.send(
                        f"⚠️ <b>util_monitor slow poll</b>\n"
                        f"Multicall took {_fetch_dt:.1f}s (alert ≥{getattr(config, 'AVAILABILITY_AGE_ALERT_SEC', 20.0):.0f}s).\n"
                        f"availability_cache aging toward {config.AVAILABILITY_MAX_AGE_SEC:.0f}s stale-fallback "
                        f"— size-aware GATE 1 degrading."
                    )
                except Exception:
                    pass

        if not utils:
            continue

        ts_now = time.time()
        for sym, util in utils.items():
            _utilization_cache[sym] = util
            _handle(sym, util)

        # Write availability to cache so sniper_loop can do size-aware gating
        for sym, raw_units in avail.items():
            availability_cache.set_availability(sym, raw_units, ts_now)

        # FIX-5 (2026-05-23, BUG-AUDIT-D): Balancer Vault depth poll.
        # Piggyback on the existing util_monitor cycle (~5s) to avoid spawning another worker.
        # Polls token.balanceOf(BALANCER_VAULT) for each debt asset enabled in
        # BALANCER_LIQ_DEBT_V2_ASSETS. profit_simulator reads cache.balancer_depth to
        # fall back to Aave FL when Balancer pool is drained (PROLIV 2026-05-22 BAL#528).
        try:
            _poll_balancer_depth()
        except Exception as _be:
            print(f"[UTIL_MONITOR] balancer poll error: {_be}")

        # Periodic summary log (every ~5 min — cadence in cycles depends on UTILIZATION_POLL_SEC)
        _log_cycle = getattr(aave_utilization_monitor, "_log_cycle", 0) + 1
        aave_utilization_monitor._log_cycle = _log_cycle
        _log_every = max(1, int(300 / max(1, UTILIZATION_POLL_SEC)))
        if _log_cycle % _log_every == 1:
            top = sorted(utils.items(), key=lambda x: x[1], reverse=True)[:3]
            # Add availability for top utilization assets (most relevant for size-aware gate)
            avail_str_parts = []
            for s, _u in top:
                a_raw = avail.get(s)
                if a_raw is not None:
                    # Decimals lookup — fallback 18 (most assets)
                    info = config.COLLATERAL_WHITELIST.get(COLLATERAL_BY_SYMBOL.get(s, ""), {})
                    decimals = info.get("decimals", 18)
                    a_human = a_raw / (10 ** decimals)
                    avail_str_parts.append(f"{s}_avail={a_human:.4f}")
            print(
                "[UTIL_MONITOR] top utilization: "
                + " | ".join(f"{s}={u:.1%}" for s, u in top)
                + ((" | " + " ".join(avail_str_parts)) if avail_str_parts else "")
            )
