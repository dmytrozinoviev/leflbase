"""
Debt Burn Scanner — VariableDebtToken burn events → instant watchlist cleanup.

Problem: borrowers who fully repay or get liquidated remain in watchlist/DB as
"dead souls" until the next refresh cycle (watchlist WARM = 90s, DB deep scan = 7200s).
During this window sniper_loop attempts TX on dead positions → not_liquidatable reverts.

Solution: subscribe to ERC-20 Transfer(from=borrower, to=0x0) events on all
VariableDebtToken contracts. These are emitted on every repayment and liquidation.

Action per burn:
  - Borrower in watchlist → PRIORITY_HOT queue → breakdown fetches on-chain data →
    if positions==[] → evicts from watchlist + marks DB inactive (existing eviction path)
  - Borrower active in DB but not in watchlist → PRIORITY_WARM queue → same eviction path

VariableDebtToken addresses are resolved once at startup via Multicall3 +
AaveProtocolDataProvider.getReserveTokensAddresses(underlying). No hardcoded addresses.

RPC: same WS key as borrow_scanner (WS_ORACLE / zRhYf). WS events = 0 CU.
HTTP fallback: rpc_logs_pool (LOW lane) if WS unavailable.
Catch-up scan: on WS reconnect, scans missed blocks via rpc_logs_pool.
"""

import asyncio
import threading
import time

from web3 import Web3
from eth_abi import decode as _abi_decode, encode as _abi_encode

import db.database as db
import config
from config import (
    WS_ORACLE, RPC_NATIVE,
    AAVE_DATA_PROVIDER, MULTICALL_ADDRESS,
    DEBT_TOKENS, EVENT_SCAN_CHUNK,
    COLLATERAL_BY_SYMBOL, RESERVE_DISCOVERY_IGNORE,
)
from queues.positions_queue import add_addresses, PRIORITY_HOT, PRIORITY_WARM
from cache.watchlist_cache import is_in_watchlist
from core.kill_switch import KILL_EVENT
from services.rpc_logs_pool import (
    acquire_logs_slot_low,
    get_logs_w3,
    get_logs_adaptive,
    on_logs_429,
)

# ── ERC-20 Transfer topic + zero-address filter ──────────────────────────────
# Transfer(address indexed from, address indexed to, uint256 value)
_TRANSFER_TOPIC = "0x" + Web3.keccak(text="Transfer(address,address,uint256)").hex()
# Burns: to = address(0) → topics[2] padded to 32 bytes
_ZERO_ADDR_TOPIC = "0x" + "0" * 64

# ── FIX-2.6 (2026-06-10): real-time LiquidationCall на том же WSS ─────────────
# До фикса единственный путь, ставивший sniper-cooldown после чужого
# LiquidationCall — aave_state_listener с poll 30s → окно «выстрелов в труп».
# Вторая подписка на этом же WS-соединении: Aave Pool + LiquidationCall topic →
# process_liquidation_call_fast() (дедуп по (tx_hash, borrower) внутри — 30s-poll
# остаётся backstop'ом без двойной обработки).
_LIQUIDATION_TOPIC = "0x" + Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()
from config import AAVE_POOL_ADDRESS as _AAVE_POOL_ADDRESS
_AAVE_POOL_LOWER = _AAVE_POOL_ADDRESS.lower()

# ── AaveProtocolDataProvider selector ─────────────────────────────────────────
_GET_RESERVE_TOKENS_SEL = Web3.keccak(text="getReserveTokensAddresses(address)")[:4]
_RESERVE_TOKENS_TYPES   = ("address", "address", "address")  # aToken, stableDebt, variableDebt

# D12-1 (P2-#12): selector для перечисления всех reserve'ов Aave (detection-only alert
# о новом листинге). getAllReservesTokens() → (string symbol, address tokenAddress)[].
_GET_ALL_RESERVES_SEL   = Web3.keccak(text="getAllReservesTokens()")[:4]
_ALL_RESERVES_TYPE      = "(string,address)[]"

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

# ── State ─────────────────────────────────────────────────────────────────────
_vdebt_to_symbol: dict[str, str] = {}   # checksummed vdebt addr → symbol
_vdebt_addresses: list[str]      = []   # for subscription + getLogs filter

# F7: set True when a runtime re-resolve adds new vdebt addresses. The open WS
# subscription filter is frozen at subscribe() time, so the WS loop must reconnect
# to pick up the updated _vdebt_addresses. Cleared right after (re)subscribe.
_resolve_dirty: bool = False

# Lazy cache of active DB borrowers — avoids per-event DB call
_active_cache:    set[str] = set()
_active_cache_ts: float    = 0.0
_ACTIVE_CACHE_TTL          = 300.0  # 5 min

# Last block processed by WS (for catch-up on reconnect)
_ws_last_block: int = 0

# Stats
_burns_total:     int = 0
_wl_queued:       int = 0
_db_queued:       int = 0
_stats_lock             = threading.Lock()

# D12-1 (P2-#12): троттл detection-only проверки новых Aave reserve'ов (раз в сутки).
_last_reserve_check_ts: float = 0.0
_RESERVE_CHECK_INTERVAL_SEC   = 86400.0


# ── Address resolution ─────────────────────────────────────────────────────────

def _resolve_vdebt_tokens() -> bool:
    """
    Resolve variableDebtToken addresses for every DEBT_TOKEN via Multicall3 +
    AaveProtocolDataProvider.getReserveTokensAddresses().

    Idempotent (F6): each call queries ONLY the still-unresolved underlyings and
    tops up _vdebt_to_symbol, so a transient partial resolution at startup self-heals
    on a later call (RPC recovered / new reserve listed). Returns True ONLY at full
    coverage (all DEBT_TOKENS resolved); the caller decides whether partial is enough
    to start (partial coverage is better than zero — only the missing debt-asset burns
    go unmonitored).
    """
    global _vdebt_addresses, _resolve_dirty

    # Full coverage already → nothing to do (idempotent early-exit).
    if len(_vdebt_to_symbol) == len(DEBT_TOKENS):
        return True

    try:
        w3 = Web3(Web3.HTTPProvider(RPC_NATIVE, request_kwargs={"timeout": 15}))
        mc = w3.eth.contract(
            address=Web3.to_checksum_address(MULTICALL_ADDRESS),
            abi=_MULTICALL_ABI,
        )
    except Exception as exc:
        print(f"[BURN_SCAN] resolve init error: {exc}")
        return False

    # Build calls ONLY for still-unresolved underlyings (idempotent top-up).
    _already = set(_vdebt_to_symbol.values())
    calls = []
    index_map = []
    for underlying_addr, info in DEBT_TOKENS.items():
        if info["symbol"] in _already:
            continue
        calldata = _GET_RESERVE_TOKENS_SEL + _abi_encode(
            ["address"], [Web3.to_checksum_address(underlying_addr)]
        )
        calls.append({
            "target":       Web3.to_checksum_address(AAVE_DATA_PROVIDER),
            "allowFailure": True,
            "callData":     calldata,
        })
        index_map.append((underlying_addr, info["symbol"]))

    if not calls:
        _vdebt_addresses = list(_vdebt_to_symbol.keys())
        return len(_vdebt_to_symbol) == len(DEBT_TOKENS)

    try:
        results = mc.functions.aggregate3(calls).call()
    except Exception as exc:
        print(f"[BURN_SCAN] aggregate3 error: {exc}")
        return False

    _before = len(_vdebt_to_symbol)
    for i, (success, data) in enumerate(results):
        _, symbol = index_map[i]
        if not success or len(data) < 32 * 3:
            print(f"[BURN_SCAN] resolve failed for {symbol}")
            continue
        try:
            decoded  = _abi_decode(_RESERVE_TOKENS_TYPES, data)
            vdebt_cs = Web3.to_checksum_address(decoded[2])   # index 2 = variableDebtToken
            # Phantom: a non-listed/migrated reserve returns (0,0,0) instead of reverting.
            # 0x0 passes the length check and inflates the "resolved N/12" counter while
            # monitoring nothing (no Transfer events ever emitted on 0x0) → invisible hole.
            if int(vdebt_cs, 16) == 0:
                print(f"[BURN_SCAN] resolve PHANTOM (0x0) for {symbol} — skipping")
                continue
            _vdebt_to_symbol[vdebt_cs] = symbol
        except Exception as exc:
            print(f"[BURN_SCAN] decode error for {symbol}: {exc}")

    _vdebt_addresses = list(_vdebt_to_symbol.keys())
    # F7: coverage grew at runtime → WS subscription filter is stale → flag reconnect.
    if len(_vdebt_to_symbol) > _before:
        _resolve_dirty = True
    missing = [info["symbol"] for info in DEBT_TOKENS.values()
               if info["symbol"] not in _vdebt_to_symbol.values()]
    print(
        f"[BURN_SCAN] resolved {len(_vdebt_addresses)}/{len(DEBT_TOKENS)} variableDebtToken addresses: "
        f"{list(_vdebt_to_symbol.values())}"
    )
    if missing:
        msg = f"vdebtToken resolve incomplete: missing {missing}"
        print(f"[BURN_SCAN] WARNING: {msg}")
        try:
            from tg import notifier as _tg
            _tg.notify_engine_error("debt_burn_scanner", msg)   # rate-limited 1/30s
        except Exception:
            pass
    return len(_vdebt_to_symbol) == len(DEBT_TOKENS)   # full coverage = success


# ── Active-borrowers cache ────────────────────────────────────────────────────

def _refresh_active_cache() -> None:
    global _active_cache, _active_cache_ts
    if time.time() - _active_cache_ts < _ACTIVE_CACHE_TTL:
        return
    try:
        _active_cache    = set(db.get_active_borrowers())
        _active_cache_ts = time.time()
    except Exception as exc:
        print(f"[BURN_SCAN] active cache refresh error: {exc}")


# ── Burn event handler ────────────────────────────────────────────────────────

def _handle_burn_log(log: dict) -> None:
    """
    Process a single Transfer(from=borrower, to=0x0) log.

    topics[1] = from = borrower (whose debt was burned).
    Decision:
      watchlist hit  → PRIORITY_HOT  (position may still be in attack zone; verify now)
      active in DB   → PRIORITY_WARM (was a known borrower; verify and evict if debt gone)
    """
    global _burns_total, _wl_queued, _db_queued

    try:
        topics = log.get("topics", [])
        if len(topics) < 3:
            return

        raw      = topics[1]
        addr_hex = "0x" + (raw.hex() if isinstance(raw, bytes) else raw[2:])[-40:]
        borrower = Web3.to_checksum_address(addr_hex)

        # Skip mints misrouted here (from=0x0); shouldn't happen with topics filter
        if borrower == "0x0000000000000000000000000000000000000000":
            return

        with _stats_lock:
            _burns_total += 1

        # Fast path: is borrower in watchlist? (lock-protected membership check —
        # raw `any(... watchlist_by_asset.values())` could RuntimeError if breakdown
        # adds a new collateral key concurrently → silently dropped burn event)
        in_watchlist = is_in_watchlist(borrower)
        if in_watchlist:
            # FIX-2.6 (2026-06-10, аудит C6): burn = repay ИЛИ чужая ликвидация —
            # в обоих случаях долг УМЕНЬШИЛСЯ, кэшированный HF<1 устарел вверх.
            # До фикса единственный путь к cooldown был 30s-poll aave_state_listener
            # → окно 0.25–30s «выстрелов в труп» (not_liquidatable → самобан, второй
            # источник массовых ревертов). Теперь cooldown ставится в реальном
            # времени (WSS), а breakdown по PRIORITY_HOT перепроверяет позицию и
            # снимает cooldown через confirm_still_liquidatable(), если HF<1
            # подтверждён (partial liq / мелкий repay — позиция ещё ликвидируема).
            try:
                from services.receipt_collector import set_cooldown_pending_verify as _scd_pv
                _scd_pv(borrower, 30.0)
            except Exception:
                pass
            add_addresses([borrower], PRIORITY_HOT)
            with _stats_lock:
                _wl_queued += 1
            sym = _vdebt_to_symbol.get(
                Web3.to_checksum_address(log.get("address", "")), "?"
            )
            print(f"[BURN_SCAN] {sym} burn → {borrower[:10]}... in watchlist → PRIORITY_HOT + 30s pending-verify cooldown")
            return

        # Slower path: known in DB? (5-min cached set)
        _refresh_active_cache()
        if borrower in _active_cache:
            add_addresses([borrower], PRIORITY_WARM)
            with _stats_lock:
                _db_queued += 1

    except Exception as exc:
        print(f"[BURN_SCAN] handle burn error: {exc}")


def _handle_liquidation_log(log: dict) -> None:
    """FIX-2.6: обработать LiquidationCall, пришедший по WSS (real-time).

    Нормализует topics/data в bytes (WS может отдавать hex-строки; в
    _extract_event_data строковый data-путь использует lstrip("0x"), который
    съедает ведущие нули значения → сдвиг ABI-офсетов), декодирует через
    aave_state_listener._extract_event_data и отдаёт в
    process_liquidation_call_fast (немедленный 30s cooldown + HOT requeue;
    дедуп там же защищает от повтора с 30s-poll backstop'а).
    """
    try:
        norm = dict(log)
        norm["topics"] = [
            bytes.fromhex(t[2:]) if isinstance(t, str) else bytes(t)
            for t in (log.get("topics") or [])
        ]
        _d = log.get("data", b"")
        if isinstance(_d, str):
            norm["data"] = bytes.fromhex(_d[2:] if _d.startswith("0x") else _d)
        else:
            norm["data"] = bytes(_d)

        from services.aave_state_listener import _extract_event_data
        data = _extract_event_data(norm)
        if not data or data.get("event_type") != "LiquidationCall":
            return
        from analysis.liquidation_call_monitor import process_liquidation_call_fast
        process_liquidation_call_fast(data)
        print(
            f"[BURN_SCAN] LiquidationCall (WSS, real-time) → "
            f"{(data.get('borrower') or '?')[:10]}... invalidated"
        )
    except Exception as exc:
        print(f"[BURN_SCAN] handle liquidation error: {exc}")


# ── HTTP getLogs scan (fallback + catch-up) ───────────────────────────────────

def _scan_block_range(w3: Web3, from_block: int, to_block: int) -> int:
    """Scan burn events in [from_block, to_block] via rpc_logs_pool. Returns burn count."""
    burns = 0
    scan_from = from_block
    while scan_from <= to_block and not KILL_EVENT.is_set():
        scan_to = min(to_block, scan_from + EVENT_SCAN_CHUNK - 1)
        try:
            acquire_logs_slot_low()
            logs, _ = get_logs_adaptive(w3, {
                "address":   _vdebt_addresses,
                "topics":    [_TRANSFER_TOPIC, None, _ZERO_ADDR_TOPIC],
                "fromBlock": scan_from,
                "toBlock":   scan_to,
            })
            for log in logs:
                _handle_burn_log(log)
                burns += 1
        except Exception as exc:
            if on_logs_429(exc):
                w3 = get_logs_w3()
            print(f"[BURN_SCAN] getLogs error ({scan_from}-{scan_to}): {exc}")
            KILL_EVENT.wait(timeout=5)
            break
        scan_from = scan_to + 1
    return burns


def _do_catchup(last_block: int) -> None:
    """Scan missed blocks since last_block after a WS reconnect."""
    try:
        w3 = get_logs_w3()
        current = w3.eth.block_number
    except Exception as exc:
        print(f"[BURN_SCAN] catch-up block_number error: {exc}")
        return
    gap = current - last_block
    if gap <= 0:
        return
    cap = 5_000
    start = max(last_block + 1, current - cap) if gap > cap else last_block + 1
    burns = _scan_block_range(get_logs_w3(), start, current)
    print(f"[BURN_SCAN] catch-up {current - start + 1} blocks → {burns} burns processed")


# ── WebSocket subscription ────────────────────────────────────────────────────

async def _ws_burn_scanner():
    global _ws_last_block, _resolve_dirty

    print("[BURN_SCAN] WebSocket connecting...")

    # Dwellir-2 WSS как PRIMARY → Lava WSS как fallback. Alchemy исключён (см. borrow_scanner).
    _ws_candidates = [u for u in [getattr(config, "WSS_DWELLIR_2", ""),
                                   WS_ORACLE] if u]
    _ws_url_idx    = 0
    _ws_fail_count = 0

    while not KILL_EVENT.is_set():

        if _ws_last_block > 0:
            try:
                await asyncio.to_thread(_do_catchup, _ws_last_block)
            except Exception as exc:
                print(f"[BURN_SCAN] catch-up error: {exc}")

        _ws_url = _ws_candidates[_ws_url_idx % len(_ws_candidates)]
        _ws_t0  = asyncio.get_event_loop().time()
        try:
            from web3 import AsyncWeb3
            from web3.providers.persistent import WebSocketProvider

            async with AsyncWeb3(WebSocketProvider(_ws_url)) as w3:
                try:
                    _ws_last_block = await w3.eth.block_number
                except Exception:
                    pass

                await w3.eth.subscribe("logs", {
                    "address": _vdebt_addresses,
                    "topics":  [_TRANSFER_TOPIC, None, _ZERO_ADDR_TOPIC],
                })
                # FIX-2.6: вторая подписка на этом же соединении — LiquidationCall
                # с Aave Pool в реальном времени (vs 30s poll aave_state_listener).
                try:
                    await w3.eth.subscribe("logs", {
                        "address": Web3.to_checksum_address(_AAVE_POOL_ADDRESS),
                        "topics":  [_LIQUIDATION_TOPIC],
                    })
                    _liq_sub_ok = True
                except Exception as _liq_sub_err:
                    _liq_sub_ok = False
                    print(f"[BURN_SCAN] LiquidationCall subscribe failed: {_liq_sub_err} — 30s poll backstop only")
                # Subscription filter now matches the current _vdebt_addresses → clear flag.
                _resolve_dirty = False

                print(
                    f"[BURN_SCAN] WebSocket subscribed — monitoring {len(_vdebt_addresses)} "
                    f"variableDebtToken contracts for burns"
                    + (" + Aave Pool LiquidationCall (real-time)" if _liq_sub_ok else "")
                )

                async for message in w3.socket.process_subscriptions():
                    if KILL_EVENT.is_set():
                        break

                    # F7: a runtime re-resolve added vdebt addresses → reconnect to
                    # re-subscribe with the updated filter (the open sub is frozen).
                    if _resolve_dirty:
                        print("[BURN_SCAN] vdebt filter changed — reconnecting to update subscription")
                        break

                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    if not result:
                        continue

                    try:
                        bn = result.get("blockNumber", 0)
                        block_num = int(bn, 16) if isinstance(bn, str) else int(bn)
                        if block_num > _ws_last_block:
                            _ws_last_block = block_num
                    except Exception:
                        pass

                    # FIX-2.6: диспетчеризация по адресу — Aave Pool = LiquidationCall,
                    # остальное = vdebt burn (фильтры подписок не пересекаются).
                    if (result.get("address") or "").lower() == _AAVE_POOL_LOWER:
                        _handle_liquidation_log(result)
                    else:
                        _handle_burn_log(result)

        except Exception as exc:
            if asyncio.get_event_loop().time() - _ws_t0 > 10.0:
                _ws_url_idx = 0
                _ws_fail_count = 0
            else:
                _ws_fail_count += 1
                if _ws_fail_count >= 3 and len(_ws_candidates) > 1:
                    _ws_url_idx = (_ws_url_idx + 1) % len(_ws_candidates)
                    _ws_fail_count = 0
                    print(f"[BURN_SCAN] WS failed 3× — switching to {_ws_candidates[_ws_url_idx][:60]}")
                else:
                    print(f"[BURN_SCAN] WebSocket error: {exc} — reconnecting in 5s")
            await asyncio.sleep(5)


# ── HTTP polling fallback ─────────────────────────────────────────────────────

def _http_burn_scanner():
    """Periodic getLogs polling when WS is unavailable."""
    w3       = get_logs_w3()
    last_blk = 0
    try:
        last_blk = w3.eth.block_number - min(500, EVENT_SCAN_CHUNK)
    except Exception:
        pass

    print("[BURN_SCAN] HTTP fallback started")

    while not KILL_EVENT.is_set():
        try:
            current = w3.eth.block_number
        except Exception as exc:
            if on_logs_429(exc):
                w3 = get_logs_w3()
            KILL_EVENT.wait(timeout=5)
            continue

        if current > last_blk:
            burns = _scan_block_range(w3, last_blk + 1, current)
            if burns:
                print(f"[BURN_SCAN] HTTP: {burns} burns in blocks {last_blk+1}–{current}")
            last_blk = current

        KILL_EVENT.wait(timeout=30)


# ── Periodic stats logger ─────────────────────────────────────────────────────

def _check_new_reserves() -> None:
    """
    D12-1 (P2-#12): detection-only alert о новом листинге Aave reserve.

    Перечисляет все reserve'ы через AaveProtocolDataProvider.getAllReservesTokens() и
    сравнивает с known = DEBT_TOKENS ∪ COLLATERAL_WHITELIST по СИМВОЛУ И АДРЕСУ. Неизвестный
    reserve → TG-алерт. НЕ авто-добавляет (swap-routing / FL-стратегия требуют ручной настройки
    — см. runbook_new_aave_reserve.md). Сравнение против ОБЪЕДИНЕНИЯ, а не только DEBT_TOKENS,
    чтобы collateral-only ассеты (cbETH/GMX/...) не флудили ложными алертами. Матч по адресу
    защищает от ребренда символа на уже-роутимом контракте (USDT → "USD₮0", 2026-05-29).
    """
    try:
        w3 = Web3(Web3.HTTPProvider(RPC_NATIVE, request_kwargs={"timeout": 15}))
        raw = w3.eth.call({
            "to":   Web3.to_checksum_address(AAVE_DATA_PROVIDER),
            "data": _GET_ALL_RESERVES_SEL,
        })
        reserves = _abi_decode([_ALL_RESERVES_TYPE], bytes(raw))[0]  # [(symbol, addr), ...]
    except Exception as exc:
        print(f"[BURN_SCAN] reserve-discovery error: {exc}")
        return

    known_syms = (
        {info["symbol"] for info in DEBT_TOKENS.values()}
        | set(COLLATERAL_BY_SYMBOL.keys())
        | RESERVE_DISCOVERY_IGNORE   # known-and-deliberately-unrouted (e.g. ezETH)
    )
    # Canonical identity is the ADDRESS, not the on-chain symbol() string. Tether renamed
    # USDT's symbol → "USD₮0" on the SAME contract the engine already routes (DEBT_TOKENS),
    # and symbol-only matching false-fired "manual routing needed" for it (2026-05-29).
    # Match by address too so a rebrand on a known reserve never re-triggers the alert.
    known_addrs = (
        {a.lower() for a in DEBT_TOKENS.keys()}
        | {a.lower() for a in COLLATERAL_BY_SYMBOL.values()}
    )
    unknown = sorted({
        sym for (sym, addr) in reserves
        if sym not in known_syms and addr.lower() not in known_addrs
    })
    if unknown:
        msg = (
            f"new Aave reserve(s) unknown to engine: {unknown} — manual routing needed "
            f"(add to DEBT_TOKENS/COLLATERAL_WHITELIST + UNISWAP_FEE_TIERS, see runbook)"
        )
        print(f"[BURN_SCAN] RESERVE_DISCOVERY: {msg}")
        try:
            from tg import notifier as _tg
            _tg.notify_reserve_discovery(unknown)   # detection-only, own rate-limit (not an engine error)
        except Exception:
            pass
    else:
        print(f"[BURN_SCAN] reserve-discovery: {len(reserves)} reserves, all known")


def _stats_loop():
    global _last_reserve_check_ts
    while not KILL_EVENT.is_set():
        KILL_EVENT.wait(timeout=3600)
        if KILL_EVENT.is_set():
            break

        # D12-1 (P2-#12): раз в сутки проверяем новый листинг Aave reserve (detection-only).
        _now = time.time()
        if _now - _last_reserve_check_ts > _RESERVE_CHECK_INTERVAL_SEC:
            _last_reserve_check_ts = _now
            _check_new_reserves()

        # F7: idempotent runtime re-resolve — top up vdebt addresses that failed at
        # startup (transient RPC) or appeared since (new reserve listing). On growth this
        # sets _resolve_dirty so the WS loop reconnects with the updated filter. No-op once
        # full coverage is reached (early-exit in _resolve_vdebt_tokens).
        try:
            if len(_vdebt_to_symbol) < len(DEBT_TOKENS):
                _resolve_vdebt_tokens()
        except Exception as exc:
            print(f"[BURN_SCAN] runtime re-resolve error: {exc}")

        with _stats_lock:
            b, wq, dq = _burns_total, _wl_queued, _db_queued
        print(
            f"[BURN_SCAN] hourly stats: burns={b} | watchlist_queued={wq} | db_queued={dq}"
        )


# ── Entry point ───────────────────────────────────────────────────────────────

def debt_burn_scanner(_w3=None):
    """
    Entry point — started from main.py as a daemon thread.
    Resolves variableDebtToken addresses, then runs WS subscription (or HTTP fallback).
    """
    # Retry resolve up to 3 times with 10s backoff. _resolve_vdebt_tokens is idempotent
    # (F6): each attempt tops up only the still-missing addresses and returns True only
    # at full coverage.
    for attempt in range(1, 4):
        if _resolve_vdebt_tokens():
            break
        if KILL_EVENT.is_set():
            return
        print(
            f"[BURN_SCAN] resolve attempt {attempt}/3 incomplete "
            f"({len(_vdebt_addresses)}/{len(DEBT_TOKENS)}) — retrying in 10s"
        )
        KILL_EVENT.wait(timeout=10)

    # Partial coverage is better than zero: only the still-missing debt-asset burns go
    # unmonitored, and the hourly runtime re-resolve (F7) keeps retrying to fill them.
    # Only a fully-empty resolution disables the worker.
    if not _vdebt_addresses:
        print("[BURN_SCAN] could not resolve ANY variableDebtToken addresses — worker disabled")
        return
    if len(_vdebt_to_symbol) < len(DEBT_TOKENS):
        print(
            f"[BURN_SCAN] starting with PARTIAL coverage "
            f"{len(_vdebt_addresses)}/{len(DEBT_TOKENS)} — missing debt-asset burns won't "
            f"trigger instant eviction until runtime re-resolve fills them"
        )

    # Hourly stats
    threading.Thread(target=_stats_loop, daemon=True, name="burn_scan_stats").start()

    if WS_ORACLE:
        try:
            asyncio.run(_ws_burn_scanner())
            return
        except ImportError:
            print("[BURN_SCAN] AsyncWeb3 not available — falling back to HTTP")
        except Exception as exc:
            print(f"[BURN_SCAN] WebSocket startup failed: {exc} — falling back to HTTP")
    else:
        print("[BURN_SCAN] WS_ORACLE not set — using HTTP polling")

    _http_burn_scanner()
