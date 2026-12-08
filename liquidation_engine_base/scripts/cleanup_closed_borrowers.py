#!/usr/bin/env python3
"""One-off hygiene: mark is_active=0 for borrowers that have CLOSED their Aave position
(on-chain totalDebtBase == 0). These accumulate as stale is_active=1 rows with a frozen
near-liq last_hf, inflating db_active (26k) far past the deep-scan cap (10k) → the genuine
near-liq tail gets starved (coverage_gap). Shrinking the active set under the cap is the
side-effect fix.

SAFETY:
  • on-chain verified via Multicall3.getUserAccountData (NOT the stale DB debt).
  • marks inactive ONLY on a SUCCESSFUL call returning totalDebtBase == 0.
  • any allowFailure miss / decode error → SKIPPED (never mark on uncertainty).
  • DRY by default; pass --apply to write. Shares the engine's Postgres pool
    (le-base, 2026-08-04) — MVCC means no busy_timeout co-existence dance needed.

Usage:  python3 scripts/cleanup_closed_borrowers.py [--apply]
"""
import sys
import time

from eth_abi import encode as abi_encode, decode as abi_decode
from web3 import Web3

import db.database as db

RPC_URL      = "https://mainnet.base.org"
AAVE_POOL    = Web3.to_checksum_address("0xA238Dd80C259a72e81d7e4664a9801593F98d1c5")  # Aave v3 Base
MULTICALL3   = Web3.to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")
SELECTOR     = Web3.keccak(text="getUserAccountData(address)")[:4]
CHUNK        = 300          # getUserAccountData sub-calls per aggregate3
APPLY        = "--apply" in sys.argv

_AGG3_ABI = [{
    "inputs": [{"components": [
        {"name": "target", "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}], "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success", "type": "bool"},
        {"name": "returnData", "type": "bytes"}], "name": "returnData", "type": "tuple[]"}],
    "stateMutability": "view", "type": "function",
}]


def main() -> None:
    w3 = Web3(Web3.HTTPProvider(RPC_URL, request_kwargs={"timeout": 30}))
    mc = w3.eth.contract(address=MULTICALL3, abi=_AGG3_ABI)

    with db.get_connection() as conn:
        addrs = [r[0] for r in conn.execute(
            "SELECT address FROM borrowers WHERE is_active = 1").fetchall()]
    print(f"[CLEANUP] {len(addrs)} active borrowers to verify on-chain (mode={'APPLY' if APPLY else 'DRY'})")

    closed: list[str] = []
    errors = checked = 0
    for i in range(0, len(addrs), CHUNK):
        chunk = addrs[i:i + CHUNK]
        calls = [(AAVE_POOL, True, SELECTOR + abi_encode(["address"],
                 [Web3.to_checksum_address(a)])) for a in chunk]
        try:
            res = mc.functions.aggregate3(calls).call({"gas": 500_000_000})
        except Exception as e:
            print(f"[CLEANUP] chunk {i}-{i+len(chunk)} RPC error: {e} → skipped")
            errors += len(chunk)
            continue
        for a, (ok, data) in zip(chunk, res):
            if not ok or len(data) < 192:
                errors += 1
                continue
            checked += 1
            total_debt = abi_decode(["uint256"] * 6, data)[1]
            if total_debt == 0:
                closed.append(a)
        if (i // CHUNK) % 10 == 0:
            print(f"[CLEANUP] …{i+len(chunk)}/{len(addrs)} checked, closed so far={len(closed)}")
        time.sleep(0.1)

    print(f"[CLEANUP] done: checked={checked} closed(debt=0)={len(closed)} skipped/errors={errors}")

    if not APPLY:
        print("[CLEANUP] DRY run — nothing written. Re-run with --apply to mark inactive.")
        return

    marked = 0
    for j in range(0, len(closed), 500):
        batch = closed[j:j + 500]
        with db.get_connection() as conn:
            conn.executemany("UPDATE borrowers SET is_active = 0 WHERE address = ?",
                             [(a,) for a in batch])
        marked += len(batch)
    print(f"[CLEANUP] APPLIED: marked {marked} borrowers is_active=0")
    with db.get_connection() as conn:
        left = conn.execute("SELECT COUNT(*) FROM borrowers WHERE is_active=1").fetchone()[0]
    print(f"[CLEANUP] active remaining: {left}")


if __name__ == "__main__":
    main()
