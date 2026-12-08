---
name: project-le-base-pipeline-doc-2026-08-14
description: "Full actual-code pipeline doc for le-base Morpho path; audit found 3 issues, 2 fixed in code same day"
metadata: 
  node_type: memory
  type: project
  originSessionId: 58ab638b-e3a6-43be-b241-2feec027a0d5
  modified: 2026-08-14T07:30:25.595Z
---

Full pipeline document written from direct code reading (not from memory/docs) at
`liquidation_engine_base/docs/2026-08-14_PIPELINE_ACTUAL.md`. Covers discovery/census (4 layers),
position-fetch+HF math, price/oracle ingestion, gate chain, execution/broadcast, kill switch,
infra plumbing (event bus, queues, DB schema, RPC pools, Telegram) — Morpho-only live path
(`SUPPORTED_PROTOCOLS=["morpho"]`, config.py:209), Aave/Compound code dormant.

**Why:** user asked for a ground-truth pipeline doc separate from the roadmap/plan docs already
in `docs/`, to have an accurate reference as the system grows.

**How to apply:** point here instead of re-deriving the pipeline from scratch. Re-verify against
code if >2-3 weeks old or after a contract/config change — this doc is a snapshot, not live state.

**Audit findings, same-day follow-up 2026-08-14 (user asked to clean up the cosmetic issues):**

1. **DRY_RUN — still open, needs a manual server check.** Local repo `.env:112` has
   `SNIPER_DRY_RUN=true`. [[project-virginia-le-base-instance-2026-08-12]] says server went LIVE
   (`SNIPER_DRY_RUN=false`) 2026-08-12 21:12 UTC. Not a contradiction — `.env` is excluded from
   rsync deploy, local/server files are independent. Before asserting live-fire status, check the
   SERVER's `.env` (`ssh ... cat /opt/le-base/.env | grep SNIPER_DRY_RUN`), not the local repo.
   Nothing to fix in code — this is an operational check, not a bug.

2. **DEX swap venue — resolved, was my own misreading, not a bug.** Initially flagged as a
   mismatch with [[project-le-base-phase6-dex-venue-research-2026-08-11]] ("DEX venue =
   Aerodrome SlipStream"). Re-checked via `git show ed5f0275` (Phase 7 contract commit): Aerodrome
   SlipStream was added only to `FlashLiquidator.sol` (Aave-path, currently dormant) — the Morpho
   contract's own v3 docstring says outright "this contract has no Camelot/Algebra code — that was
   Aave-path-only". Morpho correctly and intentionally stays on Uniswap V3 SwapRouter02 since it
   never had Camelot to replace. Memory and code agree; nothing changed.

3. **"OP=8 dead core" comment — fixed.** `core/adapters/morpho_adapter.py` (module docstring +
   `try_execute` docstring) and `workers/morpho_gate.py` carried leftover text from the S0
   scaffold sprint claiming real fire needs a contract redeploy (plan C1/SR-C) and describing
   `try_execute` as a stub. Confirmed stale — `try_execute` calls the real `try_execute_morpho`,
   and the contract was redeployed + verified byte-for-byte via `eth_getCode` 2026-08-12 (VIRGINIA.md).
   Rewrote all three comments to state current reality: fire is gated only by `SNIPER_DRY_RUN`, no
   contract blocker remains.

4. **Dead code removed.** `queues/opportunity_queue.py` (zero imports anywhere, confirmed by grep)
   deleted outright. 10 unused `core/event_types.py` constants removed (each individually verified
   zero references outside the definition file): `EXECUTE_LIQUIDATION`, `NEW_BORROWERS`,
   `PRESSURE_ALERT`, `CASCADE_DETECTED`, `PERP_LIQUIDATION_EVENT`, `RANKED_OPPORTUNITY`,
   `PROTOCOL_POSITION_UPDATE`, `ORDERFLOW_SIGNAL`, `CEX_PRICE_UPDATE`, `ORACLE_PENDING_UPDATE`.
   Left `core/unified_opportunity_engine.py` untouched — its docstring already correctly
   self-labels DORMANT, and `tg/bot.py` still reads its `get_engine()` for read-only stats, so it's
   accurately-documented dormant code, not misleading dead code.

5. **Inert Arbitrum carryover clarified, not removed.** `config.DUAL_AGGREGATOR_ASSETS` includes
   WBTC/LINK/ARB which don't exist in Base's `CHAINLINK_FEEDS` at all — added a comment explaining
   only WETH/AAVE are actually reachable on Base, left the set itself alone in case those feeds
   ever appear on Base.

Verified no regressions: `pytest -q` → same baseline as before the cleanup, 402 passed / 4 failed
(the 4 pre-existing failures are unrelated: `test_morpho_discovery.py`×2, `test_sniper_gates.py::TestHappyPath`×2).
Changes not committed — left in the working tree pending user's explicit commit instruction, per
[[feedback_v2_frozen]]-adjacent house rule of never committing without being asked.
