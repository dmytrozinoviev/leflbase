"""
Borrow Scanner — listens for Aave v3 Borrow events and feeds borrowers_queue.

Priority:
  1. WebSocket eth_subscribe("logs") → Borrow events (true push, no block range limit)
  2. HTTP eth_getLogs polling (fallback, EVENT_SCAN_CHUNK blocks per call)

WebSocket mode requires WS_ORACLE in .env (same key, wss:// prefix).

On WS reconnect: HTTP catch-up scans missed blocks before resuming WS subscription,
so no Borrow events are lost during disconnects.

Fixes (Audit #40):
  B1/B2: HTTP fallback and WS catch-up use rpc_logs_pool (not RPC_WARM directly).
  B3: _new_borrowers_count protected by threading.Lock.
"""

import asyncio
import threading
import time

from web3 import Web3

import config
from config import AAVE_POOL_ADDRESS, EVENT_SCAN_CHUNK, WS_ORACLE
from queues.borrowers_queue import add_borrowers, PRIORITY_HOT, PRIORITY_WARM
from core.kill_switch import KILL_EVENT
import db.database as db

# Counter of new borrowers detected since last [REFRESH] poll
_new_borrowers_count: int = 0
_new_borrowers_lock = threading.Lock()

# Last block number processed by WS scanner — used for catch-up on reconnect
_ws_last_block: int = 0


def pop_new_borrowers_count() -> int:
    """Return and reset the new-borrower counter (called by refresh_worker)."""
    global _new_borrowers_count
    with _new_borrowers_lock:
        count = _new_borrowers_count
        _new_borrowers_count = 0
    return count


POOL_BORROW_TOPIC = Web3.to_hex(
    Web3.keccak(
        text="Borrow(address,address,address,uint256,uint8,uint256,uint16)"
    )
)

# How far back to scan on first HTTP run (no saved state)
HTTP_INITIAL_LOOKBACK = 60   # ~2 min of Base history (2s/block; was 500 blocks on Arbitrum @0.25s)

# If saved block is older than this, reset to avoid huge catch-up.
# Raised 5000→50000 (2026-06-06, BUG-14): 5000 blocks ≈ 20 min — if WS was down 30 min+
# the old cap silently dropped borrowers who opened positions during the outage.
# ~3.5h same duration on Base (2s/block): 50_000 Arbitrum blocks (0.25s) → 6_250 Base blocks.
MAX_CATCHUP_BLOCKS = 6_250


def _handle_borrow_log(log: dict):
    """Extract onBehalfOf (borrower) from a Borrow log and queue it."""
    global _new_borrowers_count
    try:
        topics = log.get("topics", [])
        if len(topics) < 3:
            return

        # Borrow(address indexed reserve, address user,
        #        address indexed onBehalfOf, ...)
        # topics[2] = onBehalfOf — the actual borrower address
        raw  = topics[2]
        addr = Web3.to_checksum_address(
            "0x" + (raw.hex() if isinstance(raw, bytes) else raw[2:])[-40:]
        )

        add_borrowers([addr], priority=PRIORITY_HOT)  # live Borrow event
        db.upsert_borrower(addr, hf=None, debt_usd=None, coll_usd=None)
        with _new_borrowers_lock:
            _new_borrowers_count += 1

    except Exception as e:
        print(f"[SCANNER] log parse error: {e}")


def _scan_block_range_pool(w3: Web3, from_block: int, to_block: int) -> int:
    """HTTP getLogs scan via rpc_logs_pool with rate limiting (B1/B2 fix).
    Returns number of unique new borrowers discovered."""
    global _new_borrowers_count
    from services.rpc_logs_pool import (
        acquire_logs_slot_low as _acq,
        on_logs_429 as _429,
        get_logs_w3 as _get_w3,
    )
    found = 0
    scan_from = from_block
    while scan_from <= to_block:
        scan_to = min(to_block, scan_from + EVENT_SCAN_CHUNK - 1)
        try:
            _acq()
            logs = w3.eth.get_logs({
                "address": Web3.to_checksum_address(AAVE_POOL_ADDRESS),
                "topics":  [POOL_BORROW_TOPIC],
                "fromBlock": scan_from,
                "toBlock":   scan_to,
            })
            borrowers = set()
            for log in logs:
                if len(log["topics"]) < 3:
                    continue
                raw  = log["topics"][2]
                addr = Web3.to_checksum_address("0x" + raw.hex()[-40:])
                borrowers.add(addr)
            if borrowers:
                add_borrowers(list(borrowers), priority=PRIORITY_WARM)  # catch-up
                for addr in borrowers:
                    db.upsert_borrower(addr, hf=None, debt_usd=None, coll_usd=None)
                with _new_borrowers_lock:
                    _new_borrowers_count += len(borrowers)
                found += len(borrowers)
        except Exception as e:
            if _429(e):
                w3 = _get_w3()
            print(f"[SCANNER] catch-up get_logs error ({scan_from}-{scan_to}): {e}")
            break
        scan_from = scan_to + 1
    return found


def _do_ws_catchup(last_block: int) -> int:
    """Synchronous WS catch-up: scan missed blocks via rpc_logs_pool (B2 fix)."""
    from services.rpc_logs_pool import get_logs_w3 as _get_w3
    try:
        w3 = _get_w3()
        current = w3.eth.block_number
    except Exception as ce:
        print(f"[SCANNER] catch-up block_number error: {ce}")
        return 0

    gap = current - last_block
    if gap <= 0:
        return 0

    if 0 < gap <= MAX_CATCHUP_BLOCKS:
        found = _scan_block_range_pool(w3, last_block + 1, current)
        print(f"[SCANNER] catch-up {gap} blocks ({last_block + 1}–{current}): {found} new borrowers")
    else:
        catchup_from = current - MAX_CATCHUP_BLOCKS
        found = _scan_block_range_pool(w3, catchup_from, current)
        print(f"[SCANNER] catch-up capped at {MAX_CATCHUP_BLOCKS} blocks: {found} new borrowers")
    return found


# ── WebSocket subscription (true push, no getLogs limit) ─────────────────────

async def _ws_borrow_scanner():
    global _ws_last_block
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider

    print("[SCANNER] WebSocket connecting...")

    # Dwellir WSS как PRIMARY (отдельный эндпоинт от Lava) → Lava WSS как fallback.
    # Alchemy (WS_ORACLE_FALLBACK) намеренно исключён: price_feed_loop/price_worker используют
    # Alchemy как safety-net; borrow_scanner некритичен по latency — HTTP fallback покрывает.
    _ws_candidates = [u for u in [getattr(config, "WSS_DWELLIR", ""),
                                   WS_ORACLE] if u]
    _ws_url_idx    = 0
    _ws_fail_count = 0

    while not KILL_EVENT.is_set():

        # Catch-up via rpc_logs_pool — runs in thread pool to avoid blocking event loop.
        # BUG-14 fix: removed `if _ws_last_block > 0:` guard. On first start _ws_last_block=0
        # → _do_ws_catchup(0) → gap=current-0 is huge → capped at MAX_CATCHUP_BLOCKS=50000
        # blocks (~3.5h). Previously first startup skipped catchup entirely, so borrowers
        # who opened positions while the bot was offline were invisible until subgraph sync.
        if _ws_last_block == 0:
            print(f"[SCANNER] first start — startup catchup last {MAX_CATCHUP_BLOCKS} blocks (~3.5h)")
        try:
            await asyncio.to_thread(_do_ws_catchup, _ws_last_block)
        except Exception as ce:
            print(f"[SCANNER] catch-up error: {ce}")

        _ws_url  = _ws_candidates[_ws_url_idx % len(_ws_candidates)]
        _ws_t0   = asyncio.get_event_loop().time()
        try:
            async with AsyncWeb3(WebSocketProvider(_ws_url)) as w3:

                # Record block at connection time so we know where to start
                # catch-up from if this connection later drops
                try:
                    _ws_last_block = await w3.eth.block_number
                except Exception:
                    pass

                await w3.eth.subscribe("logs", {
                    "address": Web3.to_checksum_address(AAVE_POOL_ADDRESS),
                    "topics":  [POOL_BORROW_TOPIC],
                })

                print("[SCANNER] WebSocket subscribed — listening for Aave Borrow events")

                async for message in w3.socket.process_subscriptions():

                    if KILL_EVENT.is_set():
                        break

                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    if result:
                        # Track latest block from each log for catch-up on next reconnect
                        try:
                            bn = result.get("blockNumber", 0)
                            if isinstance(bn, str):
                                block_num = int(bn, 16)
                            elif isinstance(bn, int):
                                block_num = bn
                            else:
                                block_num = 0
                            if block_num > _ws_last_block:
                                _ws_last_block = block_num
                        except Exception:
                            pass
                        _handle_borrow_log(result)

        except Exception as e:
            if asyncio.get_event_loop().time() - _ws_t0 > 10.0:
                _ws_url_idx = 0     # was stable — reset to primary for recovery check
                _ws_fail_count = 0
            else:
                _ws_fail_count += 1
                if _ws_fail_count >= 3 and len(_ws_candidates) > 1:
                    _ws_url_idx = (_ws_url_idx + 1) % len(_ws_candidates)
                    _ws_fail_count = 0
                    print(f"[SCANNER] WS failed 3× — switching to {_ws_candidates[_ws_url_idx][:60]}")
                else:
                    print(f"[SCANNER] WebSocket error: {e} — reconnecting in 3s")
            await asyncio.sleep(3)


# ── HTTP polling fallback (uses rpc_logs_pool — B1 fix) ──────────────────────

def _http_borrow_scanner(_unused_w3: Web3):
    from services.rpc_logs_pool import (
        get_logs_w3,
        on_logs_429,
        acquire_logs_slot_low as _acquire_slot,
        get_logs_adaptive as _get_logs,
    )

    w3 = get_logs_w3()

    # Determine starting block from DB state
    try:
        current_block = w3.eth.block_number
    except Exception:
        current_block = 0

    saved = db.get_scanner_state("last_block")
    if saved:
        last_block = int(saved)
        gap = current_block - last_block if current_block else 0
        if gap > MAX_CATCHUP_BLOCKS:
            print(f"[SCANNER] saved block {gap} blocks behind — resetting to current-{HTTP_INITIAL_LOOKBACK}")
            last_block = max(0, current_block - HTTP_INITIAL_LOOKBACK)
            db.set_scanner_state("last_block", last_block)
    else:
        last_block = max(0, current_block - HTTP_INITIAL_LOOKBACK)

    print(f"[SCANNER] HTTP fallback from block {last_block} (current={current_block}, chunk={EVENT_SCAN_CHUNK})")

    while not KILL_EVENT.is_set():

        try:
            current_block = w3.eth.block_number
        except Exception as e:
            if on_logs_429(e):
                w3 = get_logs_w3()
            print(f"[SCANNER] block_number error: {e}")
            time.sleep(3)
            continue

        if current_block <= last_block:
            time.sleep(2)
            continue

        scan_from = last_block + 1
        scan_to   = min(current_block, scan_from + EVENT_SCAN_CHUNK - 1)

        try:
            _acquire_slot()
            logs, actual_to = _get_logs(w3, {
                "address": Web3.to_checksum_address(AAVE_POOL_ADDRESS),
                "topics":  [POOL_BORROW_TOPIC],
                "fromBlock": scan_from,
                "toBlock":   scan_to,
            })
        except Exception as e:
            if on_logs_429(e):
                w3 = get_logs_w3()
            print(f"[SCANNER] get_logs error (blocks {scan_from}-{scan_to}): {e}")
            time.sleep(3)
            continue

        borrowers = set()
        for log in logs:
            if len(log["topics"]) < 3:
                continue
            raw  = log["topics"][2]
            addr = Web3.to_checksum_address("0x" + raw.hex()[-40:])
            borrowers.add(addr)

        if borrowers:
            add_borrowers(list(borrowers), priority=PRIORITY_WARM)  # HTTP fallback catch-up
            for addr in borrowers:
                db.upsert_borrower(addr, hf=None, debt_usd=None, coll_usd=None)
            print(f"[SCANNER] blocks {scan_from}–{scan_to} | {len(borrowers)} new borrowers (http)")

        last_block = actual_to
        db.set_scanner_state("last_block", last_block)


# ── Entry point ───────────────────────────────────────────────────────────────

def borrow_scanner(w3: Web3):
    if WS_ORACLE:
        try:
            asyncio.run(_ws_borrow_scanner())
            return
        except ImportError:
            print("[SCANNER] AsyncWeb3 not available — falling back to HTTP")
        except Exception as e:
            print(f"[SCANNER] WebSocket startup failed: {e} — falling back to HTTP")
    else:
        print("[SCANNER] WS_ORACLE not set — using HTTP polling")

    _http_borrow_scanner(w3)
