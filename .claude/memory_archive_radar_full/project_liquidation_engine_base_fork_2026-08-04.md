---
name: project-liquidation-engine-base-fork-2026-08-04
description: "liquidation_engine_base/ created — fork of v3 for Base+Morpho, SQLite→Postgres migration done, config.py patched to Base (chain ID, RPC, contract addresses); Phases 3-4 still pending"
metadata: 
  node_type: memory
  type: project
  originSessionId: 59f3d76c-56fb-4acc-9e91-0b30833959a4
  modified: 2026-08-04T18:55:03.097Z
---

2026-08-04: forked `liquidation_engine_v3/` → new sibling directory
`liquidation_engine_base/` at Radar root, per [[project-le-base-dev-order-2026-08-04]]
and the précheck conclusion in `le-base/docs/PRECHECK_BASE_2026-08-03.md` (Base +
Morpho Blue priority, Aave/Compound kept as near-free add-ons — all three adapters
copied over intact). `le-base/` stays the précheck/research home; the engine code
lives in `liquidation_engine_base/`.

**Done this session (Phases 0-2 of the fork plan, file
`~/.claude/plans/steady-herding-alpaca.md`):**
- **Phase 0 — fork**: `rsync` copy excluding venv/__pycache__/.pytest_cache/logs/
  cache-artifacts/db-files/.env, fresh venv. 🔴 **Caught mid-session**: the first
  rsync's `--exclude='cache/'` accidentally deleted the entire `cache/` **Python
  package** (position_cache.py, price_cache.py, compound_watchlist.py, etc. — 31
  files, 532K), not just runtime cache data — re-copied correctly. Worth
  double-checking if any other exclude pattern name-collided with a source dir in
  future forks of this repo.
- **Phase 1 — SQLite → Postgres** (reason: 3 documented SQLite WAL-lock incidents
  in v3 history — [[feedback-restart-wal-lock-hf-batch]],
  [[project-midnight-thread-deaths-2026-07-04]], the 2026-05-29 rsync-WAL prod-DB
  destruction — all structurally removed by Postgres MVCC):
  - New `db/schema.sql` (Postgres dialect, all tables consolidated from schema.sql
    + the ~20 ALTER-TABLE migration blocks that used to live in Python `init_db()`
    — fresh install bakes final columns directly, no migration replay needed).
    Dropped `timeboost_rounds` (Timeboost/Kairos-only, no Base equivalent); kept
    `svr_events`/`orderflow_signals`/`revert_cooldowns` (generic OEV concepts).
  - `db/database.py` rewritten: `_PGConnection` wrapper reproduces sqlite3's
    `conn.execute()` shortcut + `?`→`%s` translation so ~155 call sites needed
    zero per-site changes; `psycopg2.extras.DictCursor` verified to match
    `sqlite3.Row`'s dual access (`row[0]`, `row["col"]`, `dict(row)`) exactly.
    Global `NUMERIC→float` type caster registered (Postgres's `ROUND()` has no
    double-precision overload, forcing `::numeric` casts, which return `Decimal`
    otherwise — would break arithmetic like `tg/bot.py`'s profit math mixing
    Decimal and float).
  - Real bugs found and fixed **only surfaced because of the Postgres port**,
    not present in original SQLite behavior — worth remembering as a class:
    1. `COALESCE(<TIMESTAMP column>, '0')` — a SQLite NULL-sorts-first trick —
       throws `DatetimeFieldOverflow` in Postgres (literal `'0'` isn't a valid
       timestamp, and Postgres parses it eagerly regardless of whether the NULL
       branch is ever hit). Fixed via native `ORDER BY col ASC NULLS FIRST`
       (Postgres defaults ASC to `NULLS LAST`, opposite of what was needed).
    2. **Shared-connection query poisoning**: one connection reused across many
       sequential try/except-wrapped queries (`liq_pipeline_report.py`) — if
       any one query errors, Postgres aborts the whole transaction and every
       *subsequent* query on that connection fails too (`InFailedSqlTransaction`),
       even though each has its own try/except catching it silently. SQLite has
       no equivalent failure mode, so this was invisible in v3. Fixed by giving
       each `_q_*()` helper its own `get_connection()` call. Checked
       `db/database.py` itself for the same pattern — clean (one query per
       connection throughout).
  - Folded `services/watchlist_snapshot_publisher.py`'s separate SQLite file
    (`watchlist_live.db`) into the shared Postgres pool (was a second,
    previously-unnoticed WAL-contention surface).
  - Repointed `scripts/cleanup_closed_borrowers.py`,
    `analytics/{canary_v3,full_report_v3,liq_pipeline_report}.py` at the shared
    pool; deleted `tests/test_db_busy_timeout.py` (tested a PRAGMA concept that
    no longer exists); rewrote `tests/test_resurrect_scan.py` /
    `test_inactive_null_evidence.py` fixtures against real Postgres.
  - Full test suite: 378/382 pass — 4 failures are pre-existing baseline issues
    (2 `TestHappyPath`, matches known baseline; 2 `test_morpho_discovery.py`
    `_fetch_borrowers` AttributeError, confirmed identical/pre-existing in v3
    too — a stale test referencing a renamed function, unrelated to this fork).
- **Phase 2 — chain config patch** (`config.py` + 8 other files):
  `CHAIN_ID` 8453; RPC pool trimmed to the 7 free providers the précheck actually
  smoke-tested (`le-base/research/census/rpc_pool.py`) + Alchemy paid fallback —
  everything else left empty rather than fabricating untested Base URLs;
  Timeboost/Kairos/Gattaca section left inert (no Base equivalent — flashblocks
  is architecturally different, real integration is Phase 4); `AAVE_POOL_ADDRESS`
  → `0xA238Dd80C259a72e81d7e4664a9801593F98d1c5`, `MORPHO_BLUE_ADDRESS` →
  `0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb` (both live-verified on-chain via
  RPC `get_code` this session — code_len 1933 / 15623). **Notable**: the Morpho
  address is the exact address that was hardcoded *wrong* in Arbitrum's
  `FlashLiquidatorProtocol.sol` (dead there, fixed by SR-C into a
  constructor-supplied `immutable`) — on Base it's the live, correct core, so
  no Solidity change is needed for Base, just a redeploy with this address as
  the constructor arg. `AAVE_DATA_PROVIDER` left `""` — not yet verified,
  flagged not guessed. Compound Comet market addresses also still unverified.
  Also fixed a **pre-existing bug in `tg/bot.py`** (present in v3 too, not
  introduced by this fork): `getattr(config, "ARB_RPC_NATIVE", ...)` was looking
  for an attribute name that never existed (module attribute is `RPC_NATIVE`,
  the `ARB_` prefix is only on the env-var name) — silently always fell through
  to the hardcoded Arbitrum fallback URL regardless of config. Fixed to
  `getattr(config, "RPC_NATIVE", "https://mainnet.base.org")` — matters more now
  since it would otherwise make bot admin commands (e.g. `withdrawETH`) silently
  target the wrong chain.

**Explicitly deferred (not done, by design — see plan file for why):**
- **Phase 3**: redeploy `FlashLiquidatorProtocol.sol` to Base (spends real gas,
  needs its own explicit confirmed step).
- **Phase 4**: `services/sequencer_feed.py`, `core/execution_paths.py`
  (path_a/path_b Timeboost split), `workers/sniper_broadcast.py` (Gattaca/Kairos
  broadcast), `analysis/svr_bundle_detector.py` (assumes "no public mempool" —
  false on Base/OP Stack) — all copied over as-is, Arbitrum-shaped reasoning
  baked into core logic, need a dedicated research spike on Base's flashblocks
  model before rewriting for real.
- `AAVE_DATA_PROVIDER` address lookup, Compound Comet Base market addresses.

**How to apply**: before touching `liquidation_engine_base/`, re-read the plan
file `~/.claude/plans/steady-herding-alpaca.md` for full context/line references.
For what comes after this fork (deferred Phase 3/4 above plus a much larger audit of
~70 Arbitrum-touching files found later), see
[[project-le-base-arbitrum-decoupling-plan-2026-08-04]] — that plan renumbers these two
deferred items as its Phase 7 (contract deploy) and Phase 6 (execution/broadcast
redesign) to make room for new Phase 3-5 (rename/delete/Base-data) work in between.
Local Postgres (v17, Homebrew) already running for dev/test — DB
`liquidation_engine_base`, connects via `postgresql:///liquidation_engine_base?host=localhost`
(no .env yet — DATABASE_URL defaults to this locally). Don't re-derive any of the
above from scratch; verify current state first (`git log`/`git status` in that
dir) since it may have moved on.
