---
name: project-le-base-phase7-review-fixes-2026-08-12
description: "le-base §7-R review findings (Fluid wrong pool addresses, Aerodrome tick-spacing fail-open, 3 dead selectors, deploy.js silent 0-operators) all fixed same day. All of it turned out to be Aave-only — Morpho path untouched."
metadata: 
  node_type: memory
  type: project
  originSessionId: aa9a6d15-31c5-450e-8ac0-56827f83a6ca
  modified: 2026-08-12T09:25:17.331Z
---

2026-08-12, same day as [[project-le-base-phase7-contract-2026-08-12]]: a review of
commit `ed5f0275` found a 🔴 P0 blocker + 🟠 P1 + two 🟡 P2 findings (§7-R in
`docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md`). A follow-up session fixed
all 10 plan items same day (§7-R-B), verified against real code + on-chain state, not
from the review's description alone.

**Why this matters going forward:** the review's own headline finding generalizes —
"an address exists and has code on Base" is not proof it's the *right* address. Fluid's
"weETH pool" in `workers/dex_liquidity_worker.py`/`workers/decision_worker.py` was a
byte-for-byte Arbitrum address that resolved to a real but completely different Base
pool (wstETH/ETH instead of weETH/ETH). Plain `eth_getCode` checks (used throughout
earlier Phase 2/5 sessions) cannot catch this class of bug — only comparing on-chain
`symbol()`/`token0()`/`token1()` against the label the code stores the address under
catches it. `tests/test_pool_address_guard.py` is now the standing guard for this.

**How to apply:** before trusting ANY hardcoded address anywhere in `le-base/` (new
venue, new pool, new token), run `pytest -m network tests/test_pool_address_guard.py -v`
(needs live RPC — excluded from the default suite via `pytest.ini`'s `-m "not network"`,
per [[feedback-oev-relay-forensics-method]] — check the actual on-chain content, not the
label). If a new hardcoded address category is added (e.g. a new DEX venue), extend that
test file rather than trusting a fresh manual `cast` check alone — manual checks don't
survive the next session's copy-paste.

**Surprising scope finding:** traced the actual call graph before fixing anything —
`profit_simulator.simulate_profit()` (the Fluid/Aerodrome venue-selection logic) and
`decision_worker._build_liq_calldata()` (AERODROME_TICK_SPACING lookup) are used
**exclusively** by `AaveAdapter.build_calldata()`. `MorphoAdapter.build_liquidation()`
uses `profit_router.select_best_route()` instead — zero references to Aerodrome, Fluid,
or `swap_venue` anywhere in that path. So despite [[project-liquidation-engine-base-fork-2026-08-04]]
currently being Morpho-only in practice, this entire P0/P1 review was Aave-only code —
fixed anyway on explicit user confirmation (cheap, prevents the same landmine biting a
later Aave-adapter session), but if scope is ever tight again, Aerodrome/Fluid/
AERODROME_TICK_SPACING bugs can be safely deprioritized while Morpho-only work continues.

**What changed (see the doc's §7-R-B for full detail):** Fluid venue fully disabled in
Python (dead dicts/branches removed, not just emptied) — Solidity `liquidateFluid`/
`liquidateSplit` still compile and exist but are unreachable; `AERODROME_TICK_SPACING`
lookup fail-closed (missing entry → plain `encode_liquidate()`, not `tickSpacing=1`
guess); 2 Arbitrum-era LST seed-TVL entries zeroed (`dex_liquidity_model.py`); both
deploy scripts fail-fast pre-deploy (before spending gas) if no operator keys are set;
3 dead calldata selectors + unused `get_aerodrome_price()` reader removed. Test suite:
402/4 (same baseline) + 4 new network-guard tests (deselected by default).
