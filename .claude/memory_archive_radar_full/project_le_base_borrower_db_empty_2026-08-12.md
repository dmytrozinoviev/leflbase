---
name: le-base-borrower-db-empty
description: le-base borrower discovery/ingestion pipeline is fully coded per protocol; Morpho collection was actually run 2026-08-12 (61,742 borrowers in DB) — Aave/Compound still never run
metadata: 
  node_type: memory
  type: project
  originSessionId: 9c8c776b-76c4-49e0-a37a-82aed7f870b1
  modified: 2026-08-12T15:34:33.751Z
---

As of 2026-08-12, `liquidation_engine_base/` has a complete, wired-up borrower
discovery pipeline for all 3 protocols (Aave/Compound/Morpho), started from
`main.py` when `SUPPORTED_PROTOCOLS` includes them (default: all three):

- **Aave** → `borrowers` table: `services/borrow_scanner.py` (live WS/HTTP scan),
  `services/bootstrap_borrowers.py` (one-time ~144-day historical backfill),
  `services/subgraph_sync.py` (weekly full census from The Graph).
- **Compound** → `protocol_borrowers` table (`protocol='compound'`):
  `services/compound_discovery.py` (live poller + deep backfill),
  `services/compound_ws_discovery.py`, `services/compound_subgraph_sync.py`
  (currently `COMPOUND_SUBGRAPH_ENABLED=False` — no working Base Messari
  subgraph found yet).
- **Morpho** → `protocol_borrowers` table (`protocol='morpho'`):
  `services/morpho_discovery.py` (authoritative on-chain poller + deep backfill),
  `services/morpho_census_api.py` (daily blue-api.morpho.org census),
  `services/morpho_seed.py` (one-time seed from old Arbitrum v2 DB).

Zombie/inactive detection (`is_active` flag, `db.mark_borrower_inactive` /
`mark_protocol_borrower_inactive`) is a **separate mechanism** from HF-staleness
refresh (`workers/position_refresh_worker.py` tiered HOT/WARM/COLD cadence).
They overlap only at `workers/attack_window_refresh_worker.py`'s
`stale_hf_evict_loop`, which revalidates on-chain HF and can flip a borrower to
inactive if it proves repaid. Aave has an hourly "resurrect" sweep of inactive
rows (`RESURRECT_SCAN_INTERVAL_SEC=3600`, ~40h to sweep ~161k rows); Compound/
Morpho have no resurrect sweep, only event-driven reactivation.

**Update 2026-08-12 (same day, later in session): Morpho collection actually run.**
`main.py` itself still can't start (`validate_config()` hard-exits on missing
`CONTRACT_ADDRESS` — only `MORPHO_CONTRACT_ADDRESS` is set in `.env`) and starting
it would also pull in ~30 unrelated price/HF/sniper threads and fire a live
Telegram "engine started" notification. Instead wrote a standalone runner,
`scripts/run_morpho_borrower_collection.py`, that starts only the 4 Morpho
discovery threads (`morpho_discovery_worker`, `morpho_census_api_worker`,
`morpho_deep_backfill_worker`, `morpho_ws_discovery_worker`) plus the one-time
v2-DB seed — no contract, no wallet execution path, no Telegram. Ran it against
real Base mainnet from 2026-08-12 ~05:44 onward (PID history: 38769→38797→38854→
39423→39877→40813, each restart to pick up a fix, checkpoints in `scanner_state`
survived every restart).

Three real bugs found and fixed along the way (all in `liquidation_engine_base/`,
not memory-only):
1. `config.py` `COMPOUND_DEPLOY_BLOCK=127101886` was higher than the current Base
   head (~49.9M) — impossible, almost certainly a leftover Arbitrum block number
   from the fork. Fixed to the real value `11699480` (verified via `eth_getCode`
   binary search against the Comet USDC address). Dormant until Compound
   collection is run — see "Still not run" below.
2. `services/bootstrap_borrowers.py` `BOOTSTRAP_LOOKBACK` was 144 days (6.2M
   blocks); bumped to `47_600_000` (full history from Aave Pool's real deploy
   block `2357134`, verified the same way) because `THEGRAPH_API_KEY` is unset in
   `.env` — `subgraph_sync_worker` silently no-ops without it, so bootstrap's raw
   on-chain scan is currently Aave's ONLY historical source, not a backstop over
   subgraph as the old comment assumed. Dormant until Aave collection is run.
3. `services/morpho_census_api.py` — blue-api.morpho.org hard-caps GraphQL `skip`
   pagination at 10000 globally. The original flat query truncated the census at
   ~10.5k of ~71k real Base position rows. Fixed in two layers: (a) scope each
   page to one market via `marketUniqueKey_in` (312 Base markets with
   `borrowShares_gte:"1"`, discovered via a separate paginated `markets` query) —
   raised the census from 9,524→40,929; (b) one single market
   (`0x9103c3b4e834476c9a…`) itself has 35,281 positions, over the cap even when
   scoped alone — added `_fetch_market_bisect()`, which recursively partitions
   that market's `borrowShares` value range (the only numeric range filter
   blue-api exposes) until each partition pages flat, unioning the results. This
   recovered 35,280/35,281 addresses from that one market and raised the final
   census to **61,742** (verified: `db.count_protocol_borrowers("morpho")`).
   Notably this one market's positions are almost entirely unique addresses (not
   the small-set-repeated-many-markets wash pattern seen with HERMES/RSS in
   [[project-morpho-phase-c-plan]]) — worth a separate look as a possible
   sybil/bot-farm pattern, not investigated further this session.

Also found (and worked around, not fixed in `.env`): `WS_ORACLE` in `.env` is
actually set to an Alchemy paid WSS endpoint, contradicting a stale in-code
comment in `morpho_ws_discovery.py` claiming "the paid Alchemy fallback is
deliberately excluded." User explicitly wanted zero Alchemy in this collection
run, so `morpho_ws_discovery_worker` was disabled for the run via `WS_ORACLE=`
(blank) passed as a shell env override at launch — NOT edited in `.env`, so
production runs still get whatever `.env` says. The 20-provider free rotation in
`services/rpc_protocol_pool.py` (publicnode/base.org/Tenderly/blastapi/dRPC/
GetBlock/BlockPI/Chainstack/Lava/Dwellir/Thirdweb-key/Ankr/Infura/AllThatNode/
dRPC-key/Thirdweb/1rpc/Dwellir-2/Zan/Nodereal) — used for HTTP polling and
getLogs backfill — has never included Alchemy at all; that part was already clean.

Final state 2026-08-12: `protocol_borrowers` has 61,742 active Morpho rows, live
discovery thread still running in the background (last known PID 40813,
`logs/morpho_collection_2026-08-12.log`) picking up new borrowers every ~30s.
`morpho_deep_backfill_worker` self-skips permanently now (census far above the
500-row health threshold) — this is by design, not a bug.

**Still not run**: Aave (`borrowers` table) and Compound (`protocol_borrowers`,
protocol='compound') collection — user deliberately scoped this session to
Morpho only ("Aave/Compound не сейчас"). The two dormant config fixes above
(#1 Compound deploy block, #2 Aave bootstrap lookback) are ready and waiting for
when that's picked up. `THEGRAPH_API_KEY` is still unset — if it's ever added,
`subgraph_sync_worker` (Aave) and `compound_subgraph_sync_worker` (Compound,
also needs `COMPOUND_SUBGRAPH_ENABLED=True` and a verified working Base subgraph
ID — see [[project-le-base-arbitrum-decoupling-plan-2026-08-04]] §5.6 on the
Messari registry bug for Compound's subgraph ID) would start contributing too.

**Why:** user asked directly whether borrowers were collected and whether the
zombie/refresh mechanism was implemented, then asked to actually run collection
locally before deploying — this is the answer as of 2026-08-12 end of session.

**How to apply:** don't assume the DB has borrower data just because the code
exists — check per protocol. Morpho now has real, full-coverage census data;
Aave/Compound do not yet. Before analyzing coverage/pipeline behavior for
le-base, check whether `main.py` (or the standalone runner) has actually been
run and whether the relevant Postgres rows are non-empty for THAT protocol.
Also: if `main.py` itself is ever run directly, `CONTRACT_ADDRESS` in `.env`
still needs to be set or `validate_config()` will hard-exit immediately.
