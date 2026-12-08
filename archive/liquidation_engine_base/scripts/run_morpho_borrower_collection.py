"""
Standalone Morpho-only borrower collection runner (2026-08-12).

Starts ONLY the Morpho Blue borrower-discovery layer against real Base mainnet RPC —
no Aave, no Compound, no price/HF/decision/sniper pipeline, no contract validation,
no Telegram bot. Deliberately bypasses main.py's validate_config() (which hard-exits
without CONTRACT_ADDRESS/PRIVATE_KEY — irrelevant for pure read-side discovery) and
main.py's start_workers() (which would also start ~30 unrelated threads and post a
"engine started" notification to the live Telegram channel).

Starts, matching main.py's exact wiring (main.py:850-885) minus the HF/refresh workers
(tiered refresh is a separate concern from borrower collection — see project memory
project_le_base_borrower_db_empty_2026-08-12.md):
  - seed_from_v2_db()           — one-time warm-start seed from the old Arbitrum v2 DB
  - morpho_discovery_worker      — authoritative on-chain Borrow/Repay/Liquidate poller
  - morpho_census_api_worker     — full census from blue-api.morpho.org (keyless)
  - morpho_deep_backfill_worker  — on-chain full-history backstop (MORPHO_DEPLOY_BLOCK→head,
                                    no-ops once census_api has populated >=500 rows)
  - morpho_ws_discovery_worker   — real-time WSS push

Writes into `protocol_borrowers` (protocol='morpho') in the local Postgres DB.
Safe to Ctrl+C — all workers checkpoint progress in `scanner_state` and resume on restart.
"""

import time
import threading

import db.database as db
from core.kill_switch import KILL_EVENT
from core.adapters import registry as adapters

from services.morpho_discovery import morpho_discovery_worker, morpho_deep_backfill_worker
from services.morpho_census_api import morpho_census_api_worker
from services.morpho_ws_discovery import morpho_ws_discovery_worker
from services.morpho_seed import seed_from_v2_db

_STATUS_INTERVAL_SEC = 300


def _status_loop() -> None:
    while not KILL_EVENT.is_set():
        try:
            census = db.count_protocol_borrowers("morpho")
            backfill_block = db.get_scanner_state("morpho_deep_backfill_block")
            backfill_done = db.get_scanner_state("morpho_deep_backfill_done")
            census_last = db.get_scanner_state("morpho_census_api_last_run")
            census_age_h = (
                (time.time() - int(census_last)) / 3600 if census_last else None
            )
            print(
                f"[STATUS] protocol_borrowers(morpho, active)={census} | "
                f"backfill_block={backfill_block} done={backfill_done} | "
                f"census_last_run={f'{census_age_h:.1f}h ago' if census_age_h is not None else 'never'}"
            )
        except Exception as e:
            print(f"[STATUS] error: {e}")
        if KILL_EVENT.wait(_STATUS_INTERVAL_SEC):
            break


def main() -> None:
    print("[RUN] Morpho-only borrower collection — starting")
    db.init_db()

    # Cheap, no RPC/tx — builds the Morpho adapter + binds MORPHO_OPERATOR_KEY_1..4 in
    # memory. Not a hard dependency for discovery (none of the morpho_* modules import
    # the adapter registry), included only for parity with main.py's tested startup order.
    adapters.init_adapters()

    try:
        seed_from_v2_db()
    except Exception as e:
        print(f"[RUN] morpho census seed failed (non-fatal): {e}")

    workers = [
        ("morpho_discovery", morpho_discovery_worker),
        ("morpho_census",    morpho_census_api_worker),
        ("morpho_backfill",  morpho_deep_backfill_worker),
        ("morpho_ws",        morpho_ws_discovery_worker),
        ("status",           _status_loop),
    ]
    for name, target in workers:
        threading.Thread(target=target, daemon=True, name=name).start()
        print(f"[RUN] {name} started")

    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("[RUN] KeyboardInterrupt — signaling workers to stop")
        KILL_EVENT.set()
        time.sleep(2)


if __name__ == "__main__":
    main()
