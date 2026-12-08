"""
Morpho census warm-start seed (Phase C / S4 / C8, 2026-07-20).

One-off, idempotent import of the Morpho census the v2 engine already accumulated on the server
(≈1738 active borrowers) into the v3 protocol_borrowers table, so the isolated Morpho feeder has
a warm watchlist immediately after go-live instead of waiting for blue-api + on-chain discovery
to converge. Runs once at startup, only when MORPHO_V2_SEED_DB points at an existing SQLite file.

SAFETY:
  • Read-only on the SOURCE (v2) DB; opened via a private read-only connection, never the engine's.
  • Writes only via db.upsert_protocol_borrowers_bulk (idempotent upsert — safe to run repeatedly).
  • Graceful no-op when unconfigured / file absent / schema unexpected — the census still fills
    from blue-api + event-scan (plan §3.8). A missing seed only delays warm-up, never blocks.
  • Server-only: MORPHO_V2_SEED_DB must point at the SERVER v2 DB. We never ship or read a local
    copy of a prod DB (memory: the DB is authoritative only on the server).

The seed marks itself done in scanner_state so it runs at most once per deploy.
"""

from __future__ import annotations

import os
import sqlite3

import config
import db.database as db

_DONE_KEY = "morpho_v2_census_seed_done"

# Candidate queries tried in order — the first that returns rows wins. Covers a v2 DB that mirrors
# the v3 protocol_borrowers schema, or a legacy dedicated morpho_borrowers table.
_CANDIDATE_QUERIES = (
    "SELECT DISTINCT address FROM protocol_borrowers WHERE protocol='morpho' AND is_active=1",
    "SELECT DISTINCT address FROM protocol_borrowers WHERE protocol='morpho'",
    "SELECT DISTINCT borrower FROM morpho_borrowers WHERE is_active=1",
    "SELECT DISTINCT borrower FROM morpho_borrowers",
)


def _read_v2_addresses(path: str) -> list[str]:
    """Read distinct morpho borrower addresses from the v2 SQLite DB (read-only). Never raises."""
    addrs: list[str] = []
    try:
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except Exception as e:
        print(f"[MORPHO_SEED] cannot open v2 DB {path}: {e}")
        return addrs
    try:
        cur = conn.cursor()
        for q in _CANDIDATE_QUERIES:
            try:
                cur.execute(q)
                rows = cur.fetchall()
            except Exception:
                continue
            if rows:
                addrs = [r[0] for r in rows if r and r[0]]
                print(f"[MORPHO_SEED] read {len(addrs)} addresses via: {q}")
                break
    finally:
        conn.close()
    return addrs


def seed_from_v2_db() -> int:
    """Import the v2 Morpho census into v3 protocol_borrowers (once per deploy). Returns the
    number of newly-seeded borrowers. Graceful no-op when unconfigured/absent/already done."""
    path = getattr(config, "MORPHO_V2_SEED_DB", "") or ""
    if not path:
        return 0
    if not os.path.exists(path):
        print(f"[MORPHO_SEED] MORPHO_V2_SEED_DB not found ({path}) — skipping (census fills from blue-api/event-scan)")
        return 0
    try:
        if db.get_scanner_state(_DONE_KEY) == "1":
            print("[MORPHO_SEED] already seeded this deploy — skipping")
            return 0
    except Exception:
        pass

    addresses = _read_v2_addresses(path)
    if not addresses:
        print("[MORPHO_SEED] no morpho addresses found in v2 DB — skipping (unexpected schema?)")
        return 0

    try:
        n = db.upsert_protocol_borrowers_bulk(addresses, "morpho")
    except Exception as e:
        print(f"[MORPHO_SEED] census upsert failed: {e}")
        return 0
    try:
        db.set_scanner_state(_DONE_KEY, "1")
    except Exception:
        pass
    print(f"[MORPHO_SEED] seeded {len(addresses)} v2 morpho borrowers (+{n} new) into v3 census")
    return n
