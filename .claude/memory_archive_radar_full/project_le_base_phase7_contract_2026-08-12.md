---
name: project-le-base-phase7-contract-2026-08-12
description: "le-base Phase 7 (contract) closed by code — pay_kairos removed, Camelot→Aerodrome SlipStream, two real deploy-script bugs found and fixed. Mainnet deploy still deferred."
metadata: 
  node_type: memory
  type: project
  originSessionId: 737752d4-f3e2-48e1-b31e-e491b4c06f61
  modified: 2026-08-12T08:26:40.331Z
---

2026-08-12: Phase 7 of [[project-le-base-arbitrum-decoupling-plan-2026-08-04]] closed
by code (docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §7). Full session in one
sitting per user's explicit scope choice (all-in-one, not split into subsessions).

**Why:** last thing standing between the Python engine (already Base-correct after
Phase 2-6) and a real deploy. Two Arbitrum-only mechanisms remained in the Solidity:
`pay_kairos` (Kairos Express Lane, Base has no equivalent) and Camelot (Algebra DEX,
never deployed on Base).

**What changed:**
- `pay_kairos`/Kairos Express Lane fully removed from both contracts
  (`FlashLiquidator.sol` v21, `FlashLiquidatorProtocol.sol` v3) and every Python call
  site (`analysis/calldata_encoder.py`, `core/adapters/aave_adapter.py`,
  `workers/decision_worker.py`, `workers/position_breakdown_worker.py`).
  `kairosEthReserve`→`ethSweepReserve` (mechanism kept, Kairos framing dropped).
- Camelot→**Aerodrome SlipStream** as the second LST swap venue (research closed
  2026-08-11, `le-base/docs/DEX_VENUE_RESEARCH_2026-08-11.md`). New
  `IAerodromeSwapRouter` interface — NOT wire-compatible with the existing `ISwapRouter`
  (SlipStream identifies pools by `int24 tickSpacing`, not `uint24 fee`, and its struct
  includes `deadline`, the existing SwapRouter02-shaped interface doesn't). All three
  entry points gained a new required `aeroTickSpacing` param (Camelot's Algebra didn't
  need this — fee was implicit per-pool).

**Two real bugs found and fixed, not in the original plan:**
1. `WETH` in `FlashLiquidator.sol` was Solidity `constant` (not `immutable`) still
   hardcoded to the Arbitrum address — same for the whole `profitTokenList` in both
   contracts' constructors (all Arbitrum debt-token addresses). Deployed as-is, every
   WETH-touching path breaks on Base.
2. `deploy.js`/`deploy_protocol_morpho.js` hardcoded `OHIO_WALLET`/`OPERATOR_KEY_*` as
   literal addresses — these were literally the **Arbitrum v3 server wallet and operator
   addresses**. Deploying as-is would have granted the v3 wallet operator rights on the
   Base contract. Fixed: addresses are now ALWAYS derived from the same private-key env
   vars (`OPERATOR_KEY_1..4`/`MORPHO_OPERATOR_KEY_1..4`) `config.py` already reads, via
   `Wallet(pk).address` in the JS — no second hardcoded address set exists anymore.
   `deploy_protocol.js` (2-arg constructor) was already non-functional before this
   session — `FlashLiquidatorProtocol` has required a 3rd (Morpho) arg since 2026-07-20
   (SR-C) — deleted as dead code; `deploy_protocol_morpho.js` is the only working deploy
   path for that contract now.

**Research-doc correction:** `DEX_VENUE_RESEARCH_2026-08-11.md`'s Factory address
(`0xeC8E5342...`) turned out to be the pool-implementation template contract (EIP-1167
clone target), not the factory — all state reads zero. Real factory
(`0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A`, confirmed via `SwapRouter.factory()`)
found and all 7 pools re-verified on-chain (`getPool()` + `liquidity()>0`): cbETH,
wstETH, weETH, ezETH, LBTC/cbBTC, tBTC/cbBTC all `tickSpacing=1`; AAVE/WETH
`tickSpacing=200`. Table in `config.AERODROME_TICK_SPACING`.

**Verification (no mainnet deploy — stays gated on explicit user go-ahead per
[[project-le-base-dev-order-2026-08-04]]):** `npx hardhat compile` — 24010/24576 bytes
(566 headroom). Full deploy of both contracts against a real Base mainnet fork +
ABI-shape assertions (function/event presence, Kairos/Camelot functions confirmed
absent, `liquidateAerodrome()` param types confirmed) — all passed. Python: 402
passed / 4 failed (same pre-existing baseline: `test_morpho_discovery.py`×2,
`test_sniper_gates.py::TestHappyPath`×2), zero new regressions.

**Left open, not this session's scope:** `contracts/scripts/fork_liquidation_test.js`
and `contracts/tests/morpho_liquidate.test.js` are stale legacy artifacts —
`morpho_liquidate.test.js` was already broken before this session independent of Phase 7
(tests a nonexistent `FlashLiquidator.morphoLiquidate()`, wrong constructor arg count) —
needs a full rewrite against the real `FlashLiquidatorProtocol.liquidateMorpho()`,
separate session. Actual mainnet deploy — separate, explicit confirmation required.
