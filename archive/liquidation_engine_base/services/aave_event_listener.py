"""
Aave Event Listener — Stage 5, Refresh Layer 1 (Watchlist Drift).

Polls Aave v3 Pool for position-changing events and immediately queues
affected borrowers for position_breakdown_worker to re-fetch on-chain data.

Tracked events:
  Borrow    — borrower takes more debt → HF decreases
  Repay     — borrower reduces debt → HF increases (we may have stale low-HF data)
  Withdraw  — borrower removes collateral → HF decreases
  Supply    — user adds collateral for onBehalfOf → HF increases
  LiquidationCall — competitor liquidated one of our targets → queues HOT refresh;
                    position_breakdown_worker detects empty position and evicts.

Why this matters (Watchlist Drift Layer 1):
  Without event updates, our watchlist_cache only refreshes every 5 minutes.
  A borrower who repays debt at HF=0.99 may still show HF=0.99 in cache for
  5 minutes → we attempt a NOT_LIQUIDATABLE tx → gas loss + revert.
  Event polling at 30s interval catches these changes much sooner.

Poll strategy:
  - Scan last EVENT_SCAN_CHUNK blocks for all 5 event types in one eth_getLogs call.
  - Filter results to only known borrowers (those already in watchlist_cache).
  - Queue filtered addresses into positions_queue for immediate refresh.
  - Advance last_block pointer to avoid re-scanning.

Fixes (Audit #40):
  E1: Retry init block_number 3 times; guard in main loop prevents scanning from block 0.
  E3: Docstring corrected — LiquidationCall queues HOT refresh, not direct removal.
"""

import time

from web3 import Web3

from queues.positions_queue import add_addresses, PRIORITY_HOT
from cache.watchlist_cache import watchlist_by_asset, snapshot as wl_snapshot
from analysis.watchlist_health_monitor import touch_position
from core.kill_switch import KILL_EVENT
from config import AAVE_POOL_ADDRESS, EVENT_SCAN_CHUNK, EVENT_LISTENER_POLL_SEC
from services.rpc_logs_pool import (
    get_logs_w3 as get_cold_w3,
    on_logs_429 as on_cold_429,
    acquire_logs_slot_high as _acquire_slot,
    get_logs_adaptive as _get_logs,
)
from cache import rpc_usage_tracker as _rpc_track
import services.worker_health_monitor as _health


# ── Aave v3 Pool event topic signatures ──────────────────────────────────────
# Pre-computed: keccak256(event_signature_string)

_BORROW_TOPIC = "0x" + Web3.keccak(
    text="Borrow(address,address,address,uint256,uint8,uint256,uint16)"
).hex()

_REPAY_TOPIC = "0x" + Web3.keccak(
    text="Repay(address,address,address,uint256,bool)"
).hex()

_SUPPLY_TOPIC = "0x" + Web3.keccak(
    text="Supply(address,address,address,uint256,uint16)"
).hex()

_WITHDRAW_TOPIC = "0x" + Web3.keccak(
    text="Withdraw(address,address,address,uint256)"
).hex()

_LIQUIDATION_TOPIC = "0x" + Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()

# topic[0] values we care about
_ALL_TOPICS = [
    _BORROW_TOPIC,
    _REPAY_TOPIC,
    _SUPPLY_TOPIC,
    _WITHDRAW_TOPIC,
    _LIQUIDATION_TOPIC,
]


def _extract_user_address(log: dict) -> str | None:
    """
    Extract the borrower/user address from a raw Aave v3 Pool event log.

    Aave v3 event indexed parameter layout (topic[0] = event sig):
      Borrow:          topic[1]=reserve, topic[2]=onBehalfOf, topic[3]=referralCode
      Repay:           topic[1]=reserve, topic[2]=user,       topic[3]=repayer
      Supply:          topic[1]=reserve, topic[2]=onBehalfOf, topic[3]=referralCode
      Withdraw:        topic[1]=reserve, topic[2]=user,       topic[3]=to
      LiquidationCall: topic[1]=collateral, topic[2]=debt,    topic[3]=user

    For Borrow/Repay/Supply/Withdraw: borrower/user is topic[2].
    For LiquidationCall: liquidated user is topic[3].
    """
    topics = log.get("topics", [])
    if not topics:
        return None

    event_sig = topics[0].hex() if isinstance(topics[0], bytes) else topics[0]

    # Normalize to lowercase for comparison
    event_sig_norm = event_sig.lower()
    liq_topic_norm = _LIQUIDATION_TOPIC.lower()

    if event_sig_norm == liq_topic_norm:
        # LiquidationCall: user at topic[3]
        if len(topics) < 4:
            return None
        raw = topics[3]
    else:
        # All others: user at topic[2]
        if len(topics) < 3:
            return None
        raw = topics[2]

    if isinstance(raw, bytes):
        addr_hex = raw.hex()
    else:
        addr_hex = str(raw).lstrip("0x")

    # Address is last 20 bytes (40 hex chars) of the 32-byte topic
    addr = "0x" + addr_hex[-40:]

    if Web3.is_address(addr):
        return Web3.to_checksum_address(addr)
    return None


def aave_event_listener():
    """
    Background worker: polls Aave v3 events, queues affected watchlist borrowers.
    Implements Refresh Layer 1 of the Watchlist Drift architecture.

    P2 #28 (2026-05-30): shares the same Aave-pool getLogs filter as aave_state_listener
    (different consumer + last_block pointer). Kept separate on purpose for failure
    independence — see the note in aave_state_listener() for the merge rationale.
    """
    w3 = get_cold_w3()
    aave_pool = Web3.to_checksum_address(AAVE_POOL_ADDRESS)

    print(f"[EVENT_LISTENER] started — poll interval {EVENT_LISTENER_POLL_SEC}s")

    # Initialize to current block - 1 window (avoid massive initial scan).
    # Retry up to 3 times; if all fail last_block stays 0 and the main loop
    # will recover before scanning (E1 fix).
    last_block = 0
    for _attempt in range(3):
        try:
            last_block = max(0, w3.eth.block_number - EVENT_SCAN_CHUNK)
            break
        except Exception as e:
            print(f"[EVENT_LISTENER] init block error (attempt {_attempt + 1}/3): {e}")
            KILL_EVENT.wait(timeout=5)
            if KILL_EVENT.is_set():
                return

    if last_block == 0:
        print("[EVENT_LISTENER] init block failed after retries — will recover in main loop")

    while not KILL_EVENT.is_set():

        KILL_EVENT.wait(timeout=EVENT_LISTENER_POLL_SEC)
        if KILL_EVENT.is_set():
            break

        # F5 (WARM P0 #5): heartbeat at loop top so silent death is visible to /workers + supervisor.
        _health.heartbeat("event_listener")

        # Recover last_block if init failed (E1 fix): prevent scanning from block 0
        if last_block == 0:
            try:
                last_block = max(0, w3.eth.block_number - EVENT_SCAN_CHUNK)
            except Exception:
                continue  # retry next tick

        try:
            current_block = w3.eth.block_number
            _rpc_track.record("blockNumber", "aave_event_listener")

            if current_block <= last_block:
                continue

            from_block = last_block + 1
            to_block   = min(current_block, from_block + EVENT_SCAN_CHUNK - 1)

            # Single eth_getLogs call with topic OR filter (much more efficient
            # than 5 separate calls). Adaptive range: halves toBlock on size/timeout.
            _acquire_slot()
            logs, actual_to = _get_logs(w3, {
                "fromBlock": from_block,
                "toBlock":   to_block,
                "address":   aave_pool,
                "topics":    [_ALL_TOPICS],   # OR filter: any of these as topic[0]
            })
            _rpc_track.record("getLogs", "aave_event_listener")

            last_block = actual_to  # may be < to_block if range was halved

            if not logs:
                continue

            # Extract affected borrowers
            detected: set[str] = set()
            for log in logs:
                addr = _extract_user_address(log)
                if addr:
                    detected.add(addr)

            if not detected:
                continue

            # Filter to borrowers we're currently monitoring in watchlist
            tracked: set[str] = set()
            for positions in wl_snapshot().values():
                tracked.update(positions.keys())

            to_refresh = list(detected & tracked)

            if to_refresh:
                add_addresses(to_refresh, PRIORITY_HOT)
                print(
                    f"[EVENT_LISTENER] blocks {from_block}–{to_block}: "
                    f"{len(logs)} events, {len(detected)} addresses detected, "
                    f"{len(to_refresh)} watchlist borrowers queued"
                )

        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3()
            print(f"[EVENT_LISTENER] poll error: {e}")
            # Back off briefly on errors to avoid hammering a failing RPC
            KILL_EVENT.wait(timeout=5)
