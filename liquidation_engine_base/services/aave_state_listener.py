"""
Aave State Listener — Stage 14 (Aave State Transition Engine).

Polls Aave v3 Pool for state-changing events and publishes AAVE_STATE_UPDATE
to the event bus. This enables aave_state_worker to:
  1. Force immediate HF refresh for affected watchlist borrowers
  2. Update hf_transition_detector with fresh HF velocity data
  3. Route LiquidationCall events to liquidation_call_monitor

Difference from aave_event_listener (Stage 5):
  - aave_event_listener → positions_queue → position_breakdown_worker (refresh path)
  - aave_state_listener → event bus → aave_state_worker → HF transition tracking

Both run in parallel; they serve different purposes. The event listener handles
watchlist drift correction; the state listener adds state-driven detection.

Poll interval: AAVE_STATE_POLL_SEC (default 30s, configurable)
"""

import time

from web3 import Web3

from core.event_bus import publish
from core.event_types import AAVE_STATE_UPDATE
from core.kill_switch import KILL_EVENT
from config import AAVE_POOL_ADDRESS, EVENT_SCAN_CHUNK
from services.rpc_logs_pool import (
    get_logs_w3 as get_cold_w3,
    on_logs_429 as on_cold_429,
    acquire_logs_slot_low as _acquire_slot,   # LOW priority — background state tracking
    get_logs_adaptive as _get_logs,
)
from cache import rpc_usage_tracker as _rpc_track
import services.worker_health_monitor as _health


# ── Aave v3 Pool event topic signatures ─────────────────────────────────────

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

_ALL_TOPICS = [
    _BORROW_TOPIC,
    _REPAY_TOPIC,
    _SUPPLY_TOPIC,
    _WITHDRAW_TOPIC,
    _LIQUIDATION_TOPIC,
]

_TOPIC_TO_EVENT_TYPE: dict[str, str] = {
    # Strip "0x" prefix so raw bytes.hex() lookups (no prefix) also match
    _BORROW_TOPIC.lower().lstrip("0x"):      "Borrow",
    _REPAY_TOPIC.lower().lstrip("0x"):       "Repay",
    _SUPPLY_TOPIC.lower().lstrip("0x"):      "Supply",
    _WITHDRAW_TOPIC.lower().lstrip("0x"):    "Withdraw",
    _LIQUIDATION_TOPIC.lower().lstrip("0x"): "LiquidationCall",
    # Also include with "0x" prefix for string-type topics
    _BORROW_TOPIC.lower():      "Borrow",
    _REPAY_TOPIC.lower():       "Repay",
    _SUPPLY_TOPIC.lower():      "Supply",
    _WITHDRAW_TOPIC.lower():    "Withdraw",
    _LIQUIDATION_TOPIC.lower(): "LiquidationCall",
}


def _decode_address(raw) -> str | None:
    """Decode an ABI-padded 32-byte topic into a checksum address."""
    if raw is None:
        return None
    addr_hex = raw.hex() if isinstance(raw, bytes) else str(raw).lstrip("0x")
    addr = "0x" + addr_hex[-40:]
    if Web3.is_address(addr):
        return Web3.to_checksum_address(addr)
    return None


def _extract_event_data(log: dict) -> dict | None:
    """
    Extract structured data from an Aave v3 Pool event log.

    Topic layout (Aave v3):
      Borrow:          [0]=sig, [1]=reserve, [2]=onBehalfOf, [3]=referralCode
      Repay:           [0]=sig, [1]=reserve, [2]=user,       [3]=repayer
      Supply:          [0]=sig, [1]=reserve, [2]=onBehalfOf, [3]=referralCode
      Withdraw:        [0]=sig, [1]=reserve, [2]=user,       [3]=to
      LiquidationCall: [0]=sig, [1]=collateral, [2]=debt,    [3]=user
    """
    topics = log.get("topics", [])
    if not topics:
        return None

    event_sig      = topics[0].hex() if isinstance(topics[0], bytes) else str(topics[0])
    event_sig_norm = event_sig.lower()
    event_type     = _TOPIC_TO_EVENT_TYPE.get(event_sig_norm, "Unknown")

    # Normalize: bytes.hex() returns without "0x"; string topics may include it
    liq_topic_norm_no_prefix = _LIQUIDATION_TOPIC.lower().lstrip("0x")

    liquidator = None
    debt_to_cover_raw = 0

    if event_sig_norm in (liq_topic_norm_no_prefix, _LIQUIDATION_TOPIC.lower()):
        # LiquidationCall: borrower=topic[3], collateral=topic[1], debt=topic[2]
        if len(topics) < 4:
            return None
        borrower         = _decode_address(topics[3])
        collateral_asset = _decode_address(topics[1])
        debt_asset       = _decode_address(topics[2])

        # Decode non-indexed data fields.
        # ABI layout: debtToCover (32B) | liquidatedCollateralAmount (32B) | liquidator (32B) | receiveAToken (32B)
        data_raw = log.get("data", b"")
        data_bytes = data_raw if isinstance(data_raw, (bytes, bytearray)) else bytes.fromhex(str(data_raw).lstrip("0x"))
        debt_to_cover_raw = 0
        if len(data_bytes) >= 32:
            debt_to_cover_raw = int.from_bytes(data_bytes[0:32], "big")
        if len(data_bytes) >= 96:
            liquidator = "0x" + data_bytes[64:96][-20:].hex()
    else:
        # Borrow / Repay / Supply / Withdraw: user=topic[2]
        if len(topics) < 3:
            return None
        borrower         = _decode_address(topics[2])
        collateral_asset = None
        debt_asset       = None

    if not borrower:
        return None

    tx_hash_raw = log.get("transactionHash", b"")
    tx_hash = tx_hash_raw.hex() if isinstance(tx_hash_raw, bytes) else str(tx_hash_raw)

    return {
        "event_type":        event_type,
        "borrower":          borrower,
        "collateral_asset":  collateral_asset,
        "debt_asset":        debt_asset,
        "liquidator":        liquidator,
        "debt_to_cover_raw": debt_to_cover_raw,  # uint256 in debt token units, 0 for non-LiquidationCall
        "block_number":      log.get("blockNumber", 0),
        "tx_hash":           tx_hash,
    }


def aave_state_listener():
    """
    Background worker: polls Aave v3 events, publishes AAVE_STATE_UPDATE to event bus.
    Complements aave_event_listener (Stage 5) with event-bus integration for
    HF transition tracking and missed liquidation detection.

    P2 #28 (2026-05-30): NOTE — this worker and aave_event_listener both getLogs the SAME
    Aave pool address with the same [_ALL_TOPICS] filter, on independent last_block pointers
    and poll intervals → ~2× getLogs on overlapping block ranges. Kept deliberately separate:
    they feed different consumers (this → AAVE_STATE_UPDATE / missed-liq; event_listener →
    PRIORITY_HOT watchlist requeue) and the independence means one worker dying does not take
    the other down. The duplicated getLogs is on a 30s-interval cold poll (negligible CU). If
    cold-pool budget ever needs it, fold both into one fetch dispatching to both consumers.
    """
    import config as _cfg
    poll_sec = getattr(_cfg, "AAVE_STATE_POLL_SEC", 30)

    w3        = get_cold_w3()
    aave_pool = Web3.to_checksum_address(AAVE_POOL_ADDRESS)

    print(f"[AAVE_STATE_LISTENER] started — poll interval {poll_sec}s")

    # P2 #29 (2026-05-30): retry init up to 3× and recover in-loop — ported from
    # aave_event_listener's E1 fix. Without this, an RPC flake on the single init call left
    # last_block=0, and the first loop scanned from block 1 (current_block > 0) — a pointless
    # multi-million-block crawl that floods cold-RPC and never catches up to head.
    last_block = 0
    for _attempt in range(3):
        try:
            last_block = max(0, w3.eth.block_number - EVENT_SCAN_CHUNK)
            break
        except Exception as e:
            print(f"[AAVE_STATE_LISTENER] init block error (attempt {_attempt + 1}/3): {e}")
            KILL_EVENT.wait(timeout=5)
            if KILL_EVENT.is_set():
                return

    if last_block == 0:
        print("[AAVE_STATE_LISTENER] init block failed after retries — will recover in main loop")

    while not KILL_EVENT.is_set():
        KILL_EVENT.wait(timeout=poll_sec)
        if KILL_EVENT.is_set():
            break

        # F5 (WARM P0 #5): heartbeat at loop top so silent death is visible to /workers + supervisor.
        _health.heartbeat("aave_state_listener")

        # P2 #29: recover last_block if init failed (E1) — never scan from block 0/1.
        if last_block == 0:
            try:
                last_block = max(0, w3.eth.block_number - EVENT_SCAN_CHUNK)
            except Exception:
                continue  # retry next tick

        try:
            current_block = w3.eth.block_number
            _rpc_track.record("blockNumber", "aave_state_listener")
            if current_block <= last_block:
                continue

            from_block = last_block + 1
            to_block   = min(current_block, from_block + EVENT_SCAN_CHUNK - 1)

            _acquire_slot()
            logs, actual_to = _get_logs(w3, {
                "fromBlock": from_block,
                "toBlock":   to_block,
                "address":   aave_pool,
                "topics":    [_ALL_TOPICS],
            })
            _rpc_track.record("getLogs", "aave_state_listener")

            last_block = actual_to  # may be < to_block if range was halved

            if not logs:
                continue

            events_data: list[dict] = []
            for log in logs:
                data = _extract_event_data(log)
                if data:
                    events_data.append(data)

            if not events_data:
                continue

            publish({
                "type":       AAVE_STATE_UPDATE,
                "events":     events_data,
                "from_block": from_block,
                "to_block":   to_block,
                "timestamp":  time.time(),
            })

            n_liq = sum(1 for e in events_data if e["event_type"] == "LiquidationCall")
            # Log only when liquidation events are detected — routine Borrow/Repay/Supply/Withdraw is noise
            if n_liq > 0:
                print(
                    f"[AAVE_STATE_LISTENER] blocks {from_block}–{to_block}: "
                    f"{len(logs)} events ({n_liq} LiquidationCall) → AAVE_STATE_UPDATE"
                )

        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3()
            print(f"[AAVE_STATE_LISTENER] poll error: {e}")
            KILL_EVENT.wait(timeout=5)
