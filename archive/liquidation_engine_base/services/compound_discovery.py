"""
Compound discovery + event listener (Phase B, 2026-06-17) — ISOLATED, Aave-safe.

Maintains the Compound borrower census (DB protocol_borrowers, protocol='compound')
that workers/compound_scan_worker.py scans. One daemon polls both Comet markets via
the shared rpc_logs_pool:

  • Withdraw(base)      — the borrow action in Comet (also emitted by lenders
                          withdrawing deposits → filtered by borrowBalanceOf>0).
                          New borrowers → upsert into census.
  • AbsorbDebt          — borrower liquidated (by us or a competitor) → mark inactive
                          + evict from the shared watchlist / record cache.
  • SupplyCollateral    — borrower topped up collateral → HF improved → evict from
                          watchlist (scan worker re-adds if still at risk).

On first start it looks back _INITIAL_LOOKBACK blocks (≈1h) so a restart re-discovers
recent borrowers without a separate one-off bootstrap script.

Dormant until enabled: started from main.py only when "compound" ∈ SUPPORTED_PROTOCOLS.
"""

from __future__ import annotations

import time

from web3 import Web3

import config
import db.database as db
from core.kill_switch import KILL_EVENT
from services.rpc_logs_pool import (
    get_logs_w3 as _get_logs_w3,
    on_logs_429 as _on_429,
    acquire_logs_slot_high as _acquire_slot,
    acquire_logs_slot_low as _acquire_slot_low,
)
from services.compound_positions_fetcher import CompoundPositionsFetcher
# Variant A: the borrow-filter multicall runs on the isolated protocol cold pool.
from services.rpc_protocol_pool import get_protocol_w3 as get_cold_w3
import workers.compound_scan_worker as _feeder

_COMET_ADDRESSES = [
    "0x9c4ec768c28520B50860ea7a15bd7213a9fF58bf",  # cUSDCv3
    "0x6f7D514bbD4aFf3BcD1140B7344b32f063dEe486",  # cWETHv3
]

_WITHDRAW_TOPIC = "0x" + Web3.keccak(text="Withdraw(address,address,uint256)").hex()
_ABSORB_DEBT_TOPIC = "0x" + Web3.keccak(text="AbsorbDebt(address,address,uint256,uint256)").hex()
_SUPPLY_COLLATERAL_TOPIC = "0x" + Web3.keccak(text="SupplyCollateral(address,address,address,uint256)").hex()

_CHUNK_BLOCKS = 2_000
_POLL_SEC = float(getattr(config, "COMPOUND_EVENT_POLL_SEC", 30))
_INITIAL_LOOKBACK = 1_800   # ≈1h of Base blocks (2s/block; was 14_400 @0.25s on Arbitrum)


def _topic_addr(raw) -> str:
    """Decode an indexed address topic (32-byte, right-aligned)."""
    return Web3.to_checksum_address("0x" + raw.hex()[-40:])


def _filter_and_upsert_borrowers(candidates: set, priority: bool = False) -> int:
    """Keep only addresses with live debt (borrowBalanceOf>0) and upsert into census.
    `priority=True` (real-time WS/poller discovery) also fast-tracks the active borrowers to
    the scan worker's priority HF-check (Aave hf_batch parity) so a new at-risk borrower is
    onboarded in ~seconds, not a full admission rotation. `priority=False` for bulk backfill."""
    if not candidates:
        return 0
    try:
        fetcher = CompoundPositionsFetcher(get_cold_w3())
        active = fetcher.active_borrowers(list(candidates))
    except Exception as e:
        print(f"[COMPOUND_DISCOVERY] borrow filter failed: {e}")
        return 0
    n = 0
    for addr in active:
        try:
            db.upsert_protocol_borrower(addr, "compound")
            n += 1
        except Exception:
            pass
    if priority and active:
        try:
            _feeder.enqueue_priority_admit(list(active))
        except Exception:
            pass
    return n


def compound_discovery_worker() -> None:
    """Background daemon: census discovery (Withdraw) + eviction (AbsorbDebt/SupplyCollateral)."""
    print(f"[COMPOUND_DISCOVERY] started — polling {len(_COMET_ADDRESSES)} Comet markets every {_POLL_SEC:.0f}s")
    w3 = _get_logs_w3()
    last_block: dict[str, int] = {}
    try:
        current = w3.eth.block_number
        for addr in _COMET_ADDRESSES:
            last_block[addr] = max(0, current - _INITIAL_LOOKBACK)
    except Exception:
        for addr in _COMET_ADDRESSES:
            last_block[addr] = 0

    while not KILL_EVENT.is_set():
        try:
            w3 = _get_logs_w3()
            if w3 is None:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue
            try:
                current = w3.eth.block_number
            except Exception:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue

            new_candidates: set = set()
            absorbed = 0
            recovered = 0

            for comet_addr in _COMET_ADDRESSES:
                from_block = last_block[comet_addr] + 1
                if from_block > current:
                    continue
                to_block = min(from_block + _CHUNK_BLOCKS - 1, current)
                cs_comet = Web3.to_checksum_address(comet_addr)

                # ── Withdraw (borrow action) → new census candidates ──
                try:
                    _acquire_slot()
                    logs = w3.eth.get_logs({
                        "address": cs_comet, "topics": [_WITHDRAW_TOPIC],
                        "fromBlock": from_block, "toBlock": to_block,
                    })
                    for log in logs:
                        try:
                            new_candidates.add(_topic_addr(log["topics"][1]))  # src = borrower
                        except Exception:
                            pass
                except Exception as e:
                    if _on_429(e):
                        w3 = _get_logs_w3()
                    # don't advance block on failure — retry this range next cycle
                    continue

                # ── AbsorbDebt (liquidated) → evict ──
                try:
                    _acquire_slot()
                    logs = w3.eth.get_logs({
                        "address": cs_comet, "topics": [_ABSORB_DEBT_TOPIC],
                        "fromBlock": from_block, "toBlock": to_block,
                    })
                    for log in logs:
                        try:
                            borrower = _topic_addr(log["topics"][2])  # borrower (2nd indexed)
                            db.mark_protocol_borrower_inactive(borrower, "compound")
                            _feeder.evict_borrower(borrower)
                            absorbed += 1
                        except Exception:
                            pass
                except Exception as e:
                    if _on_429(e):
                        w3 = _get_logs_w3()

                # ── SupplyCollateral (HF improved) → evict from watchlist ──
                try:
                    _acquire_slot()
                    logs = w3.eth.get_logs({
                        "address": cs_comet, "topics": [_SUPPLY_COLLATERAL_TOPIC],
                        "fromBlock": from_block, "toBlock": to_block,
                    })
                    for log in logs:
                        try:
                            dst = _topic_addr(log["topics"][2])  # dst = borrower
                            _feeder.evict_borrower(dst)
                            recovered += 1
                        except Exception:
                            pass
                except Exception as e:
                    if _on_429(e):
                        w3 = _get_logs_w3()

                last_block[comet_addr] = to_block

            added = _filter_and_upsert_borrowers(new_candidates, priority=True)
            if added or absorbed or recovered:
                print(f"[COMPOUND_DISCOVERY] +{added} borrowers, absorbed={absorbed}, recovered={recovered}")

        except Exception as e:
            print(f"[COMPOUND_DISCOVERY] loop error: {e}")

        if KILL_EVENT.wait(_POLL_SEC):
            break


# ── (2) Deep eth_getLogs backfill — backstop when subgraph unavailable ───────────────
_BACKFILL_BLOCK_KEY = "compound_deep_backfill_block"
_BACKFILL_DONE_KEY = "compound_deep_backfill_done"
_BACKFILL_SAVE_EVERY = 50   # chunks between progress flush
_BACKFILL_FLUSH_CANDS = 2_000  # filter+upsert when this many candidates accumulate


def compound_deep_backfill_worker() -> None:
    """One-off full-history Withdraw scan (Comet deploy block → head), progress-saved, LOW
    RPC priority so it never starves the live poller. Finds every historical borrower, then
    keeps only those with CURRENT debt (active_borrowers filter). Skipped when the subgraph
    already seeded a healthy census, or when already complete. Backstop for no-API-key setups."""
    if not getattr(config, "COMPOUND_DEEP_BACKFILL_ENABLED", True):
        return
    if db.get_scanner_state(_BACKFILL_DONE_KEY) == "1":
        print("[COMPOUND_BACKFILL] already complete — skipping")
        return
    subgraph_on = (getattr(config, "COMPOUND_SUBGRAPH_ENABLED", True)
                   and bool(getattr(config, "THEGRAPH_API_KEY", "")))
    try:
        census = db.count_protocol_borrowers("compound")
    except Exception:
        census = 0
    if subgraph_on and census >= int(getattr(config, "COMPOUND_DEEP_BACKFILL_MIN_CENSUS", 500)):
        print(f"[COMPOUND_BACKFILL] subgraph active + census={census} → backfill not needed")
        return

    start = int(db.get_scanner_state(_BACKFILL_BLOCK_KEY)
                or getattr(config, "COMPOUND_DEPLOY_BLOCK", 127101886))
    w3 = _get_logs_w3()
    try:
        head = w3.eth.block_number
    except Exception:
        print("[COMPOUND_BACKFILL] head block unavailable — aborting")
        return
    print(f"[COMPOUND_BACKFILL] start — block {start} → head {head} (~{max(0, head - start) // 1_000_000}M blocks, LOW priority)")

    candidates: set = set()
    from_block = start
    chunks = 0
    while from_block <= head and not KILL_EVENT.is_set():
        to_block = min(from_block + _CHUNK_BLOCKS - 1, head)
        failed = False
        for comet_addr in _COMET_ADDRESSES:
            try:
                _acquire_slot_low()
                logs = w3.eth.get_logs({
                    "address": Web3.to_checksum_address(comet_addr), "topics": [_WITHDRAW_TOPIC],
                    "fromBlock": from_block, "toBlock": to_block,
                })
                for log in logs:
                    try:
                        candidates.add(_topic_addr(log["topics"][1]))
                    except Exception:
                        pass
            except Exception as e:
                if _on_429(e):
                    w3 = _get_logs_w3()
                failed = True
                break
        if failed:
            if KILL_EVENT.wait(2.0):
                break
            continue  # retry same range
        from_block = to_block + 1
        chunks += 1
        if len(candidates) >= _BACKFILL_FLUSH_CANDS or chunks % _BACKFILL_SAVE_EVERY == 0:
            added = _filter_and_upsert_borrowers(candidates)
            candidates = set()
            try:
                db.set_scanner_state(_BACKFILL_BLOCK_KEY, str(from_block))
            except Exception:
                pass
            if added:
                print(f"[COMPOUND_BACKFILL] block {from_block}/{head} (+{added} active borrowers)")

    if candidates:
        _filter_and_upsert_borrowers(candidates)
    if from_block > head and not KILL_EVENT.is_set():
        try:
            db.set_scanner_state(_BACKFILL_DONE_KEY, "1")
        except Exception:
            pass
        print(f"[COMPOUND_BACKFILL] COMPLETE — scanned to head {head}")
