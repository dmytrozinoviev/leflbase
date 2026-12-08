"""
Protocol State Worker — Stage 19 (Orderflow Strategy Layer).

Monitors Aave v3 Borrow and Withdraw events for borrowers NOT yet in watchlist,
catching high-risk positions immediately after they appear on-chain.

Why this EXTENDS (not duplicates) aave_event_listener:
  aave_event_listener:    re-queues borrowers ALREADY IN watchlist for refresh.
  protocol_state_worker:  discovers NEW borrowers from Borrow/Withdraw events
                          and immediately adds them to the monitoring pipeline.

Without protocol_state_worker, a new borrower who takes a large loan at HF=1.03
won't be discovered until the next borrow_scanner cycle (up to 1 hour).
With protocol_state_worker, they're queued for position_breakdown_worker
within PROTOCOL_STATE_SCAN_SEC seconds of the on-chain event.

Events monitored:
  Borrow   — new/increased debt → HF decreases → liquidation risk
  Withdraw — collateral removed → HF decreases → liquidation risk

Events NOT monitored (they improve HF):
  Repay    — debt repaid → HF increases → no liquidation risk
  Supply   — collateral added → HF increases → no liquidation risk

Pipeline:
  Borrow/Withdraw event detected
    ↓
  Borrower already in watchlist? → skip (aave_event_listener handles it)
    ↓
  Add borrower to positions_queue → position_breakdown_worker fetches HF
    ↓
  If HF < HF_WATCHLIST_THRESHOLD → added to watchlist_cache for monitoring
    ↓
  hf_worker monitors going forward

Fixes (Audit #40):
  P1: new borrowers queued at PRIORITY_WARM (was PRIORITY_COLD).
  P2: last_block lookback = EVENT_SCAN_CHUNK (~8 min) on restart (was 5 blocks = 1.25s).
  P3: last_block persisted to DB — survives restart without gaps.
  P4: removed noisy hardcoded pre-signal creation (hf_after=1.05 for every borrower).
  P5: separate acquire_slot calls for blockNumber and getLogs.
"""

import threading

from web3 import Web3

from core.kill_switch import KILL_EVENT
from services.url_mask import mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
from config import (
    PROTOCOL_STATE_ENABLED,
    PROTOCOL_STATE_SCAN_SEC,
    AAVE_POOL_ADDRESS,
    EVENT_SCAN_CHUNK,
)
from cache.watchlist_cache import watchlist_by_asset, snapshot as wl_snapshot
from queues.positions_queue import add_addresses, PRIORITY_WARM
import db.database as _db
from cache import rpc_usage_tracker as _rpc_track
import services.worker_health_monitor as _health


# ── Aave v3 event topics ──────────────────────────────────────────────────────

_BORROW_TOPIC = "0x" + Web3.keccak(
    text="Borrow(address,address,address,uint256,uint8,uint256,uint16)"
).hex()

_WITHDRAW_TOPIC = "0x" + Web3.keccak(
    text="Withdraw(address,address,address,uint256)"
).hex()

# OR filter: match either topic
_RISK_TOPICS = [_BORROW_TOPIC, _WITHDRAW_TOPIC]

# Lowercase versions for comparison
_BORROW_SIG   = _BORROW_TOPIC.lower()
_WITHDRAW_SIG = _WITHDRAW_TOPIC.lower()

# DB key for persistent block pointer
_DB_BLOCK_KEY = "proto_state_last_block"


# ── Worker stats ──────────────────────────────────────────────────────────────

_lock  = threading.Lock()
_stats = {
    "scans":            0,
    "events_processed": 0,
    "new_borrowers":    0,    # not yet in watchlist → queued
    "known_skipped":    0,    # already in watchlist (handled by event_listener)
    "borrowers_queued": 0,
}
_last_new: list[str] = []
_MAX_LAST = 5


def get_stats() -> dict:
    with _lock:
        return {**_stats, "last_new_borrowers": list(_last_new)}


# ── Address extractor ─────────────────────────────────────────────────────────

def _extract_user(log: dict) -> tuple[str | None, str]:
    """
    Extract borrower address and event type from a Borrow or Withdraw log.
    Returns (checksummed_address or None, event_type_str).

    Aave v3 indexed topic layout (topic[0] = event sig):
      Borrow:   topic[1]=reserve, topic[2]=onBehalfOf, topic[3]=referralCode
      Withdraw: topic[1]=reserve, topic[2]=user,       topic[3]=to
    Borrower address is always topic[2].
    """
    topics = log.get("topics", [])
    if len(topics) < 3:
        return None, "unknown"

    sig = topics[0]
    if isinstance(sig, bytes):
        sig = "0x" + sig.hex()
    sig = str(sig).lower()

    event_type = "Borrow" if sig == _BORROW_SIG else "Withdraw"

    raw = topics[2]
    if isinstance(raw, bytes):
        addr_hex = raw.hex()
    else:
        addr_hex = str(raw).lstrip("0x")

    addr = "0x" + addr_hex[-40:]
    try:
        return Web3.to_checksum_address(addr), event_type
    except Exception:
        return None, event_type


# ── Main worker ───────────────────────────────────────────────────────────────

def protocol_state_worker():
    """
    Background worker: discovers new risky borrowers from Aave Borrow/Withdraw events.
    Runs every PROTOCOL_STATE_SCAN_SEC seconds.
    """
    if not PROTOCOL_STATE_ENABLED:
        print("[PROTO_STATE] disabled (PROTOCOL_STATE_ENABLED=False)")
        return

    from services.rpc_logs_pool import (
        get_logs_w3 as get_cold_w3,
        on_logs_429 as on_cold_429,
        acquire_logs_slot_low as _acquire_slot,
        get_logs_adaptive as _get_logs,
    )
    w3   = get_cold_w3()
    pool = Web3.to_checksum_address(AAVE_POOL_ADDRESS)

    print(
        f"[PROTO_STATE] started — poll {PROTOCOL_STATE_SCAN_SEC}s, "
        f"monitoring Borrow+Withdraw for new borrowers"
    )

    # P2 fix: use EVENT_SCAN_CHUNK lookback (~8 min) instead of 5 blocks.
    # P3 fix: restore from DB if available to survive restarts without gaps.
    try:
        current_at_start = w3.eth.block_number
    except Exception:
        current_at_start = 0

    saved = _db.get_scanner_state(_DB_BLOCK_KEY) if current_at_start else None
    if saved:
        saved_block = int(saved)
        gap = current_at_start - saved_block
        if 0 < gap <= 50_000:
            last_block = saved_block
            print(f"[PROTO_STATE] resumed from DB block {last_block} (gap={gap})")
        else:
            last_block = max(0, current_at_start - EVENT_SCAN_CHUNK)
    else:
        last_block = max(0, current_at_start - EVENT_SCAN_CHUNK)

    while not KILL_EVENT.is_set():
        _health.heartbeat("protocol_state_worker")
        KILL_EVENT.wait(timeout=PROTOCOL_STATE_SCAN_SEC)
        if KILL_EVENT.is_set():
            break

        # P5 fix: blockNumber gets its own slot
        try:
            _acquire_slot()
            current_block = w3.eth.block_number
            _rpc_track.record("blockNumber", "protocol_state_worker")
        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3()
            print(f"[PROTO_STATE] blockNumber error: {_mask_urls(e)[:200]}")
            continue

        if current_block <= last_block:
            continue

        from_block = last_block + 1
        to_block   = min(current_block, from_block + EVENT_SCAN_CHUNK - 1)

        with _lock:
            _stats["scans"] += 1

        try:
            # P5 fix: getLogs gets its own slot
            _acquire_slot()
            logs, actual_to = _get_logs(w3, {
                "fromBlock": from_block,
                "toBlock":   to_block,
                "address":   pool,
                "topics":    [_RISK_TOPICS],   # OR filter across both event types
            })
            last_block = actual_to
            _rpc_track.record("getLogs", "protocol_state_worker")
        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3()
            print(f"[PROTO_STATE] getLogs error: {e}")
            continue

        # P3 fix: persist block pointer after each successful scan
        try:
            _db.set_scanner_state(_DB_BLOCK_KEY, str(last_block))
        except Exception:
            pass

        if not logs:
            continue

        # Current watchlist set (snapshot — fine for filtering)
        tracked: set[str] = set()
        for positions in wl_snapshot().values():
            tracked.update(positions.keys())

        new_borrowers: list[str] = []

        for log in logs:
            addr, event_type = _extract_user(log)
            if not addr:
                continue

            with _lock:
                _stats["events_processed"] += 1

            if addr in tracked:
                # aave_event_listener already handles watchlist borrowers
                with _lock:
                    _stats["known_skipped"] += 1
                continue

            # New borrower: queue for position_breakdown_worker
            new_borrowers.append(addr)

        if new_borrowers:
            unique = list(set(new_borrowers))
            # P1 fix: PRIORITY_WARM — new risky borrowers processed ahead of background scans
            add_addresses(unique, PRIORITY_WARM)

            with _lock:
                _stats["new_borrowers"]    += len(unique)
                _stats["borrowers_queued"] += len(unique)
                _last_new[:] = (unique[:_MAX_LAST] + _last_new)[:_MAX_LAST]

            print(
                f"[PROTO_STATE] blocks {from_block}–{to_block}: "
                f"{len(logs)} events → {len(unique)} new borrowers queued (WARM)"
            )

    print("[PROTO_STATE] stopped")
