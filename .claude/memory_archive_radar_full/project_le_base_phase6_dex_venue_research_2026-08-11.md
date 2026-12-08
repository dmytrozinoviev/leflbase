---
name: project-le-base-phase6-dex-venue-research-2026-08-11
description: "le-base Phase 6 research (c) closed — Aerodrome SlipStream (a Uniswap V3 fork, cheap integration) recommended as second swap-venue on Base; LBTC has zero real Uniswap V3 liquidity and is currently unliquidatable, 4 more whitelist assets are on 1-2 orders of magnitude thinner Uniswap pools than what's actually available"
metadata: 
  node_type: memory
  type: project
  originSessionId: 52464f79-0e30-47a7-970b-c4a04879e74e
  modified: 2026-08-11T15:33:07.988Z
---

2026-08-11: closed research-item 3 (§6.1) of Phase 6 in
[[project-le-base-arbitrum-decoupling-plan-2026-08-04]] — the last of three
independent Phase 6 research branches, all closed same day (see also
[[project-le-base-phase6-flashblocks-oev-research-2026-08-11]] and
[[project-le-base-phase6-public-mempool-hypothesis-2026-08-11]]). Written up
in `liquidation_engine_base/docs/DEX_VENUE_RESEARCH_2026-08-11.md`.

**Method:** real dexpaprika liquidity data (not dashboard TVL) for all 13
`COLLATERAL_WHITELIST`/Morpho-added assets, compared against the actual
`UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS` values already in `config.py` (Phase 5,
2026-08-05, same measurement method — apples-to-apples).

**Key finding — the liquidity gap is severe, not marginal:**
- **LBTC: $0 real Uniswap V3 liquidity** (confirmed — no real pool exists,
  which is why `UNISWAP_FEE_TIERS` has no entry for it today) vs **$3.46M on
  Aerodrome SlipStream** (LBTC/cbBTC). The asset is Aave-whitelisted but
  **currently unliquidatable on Base** without this venue.
- **cbETH**: current route $34.9k (Uniswap) vs **$4.46M** on Aerodrome
  SlipStream — **~128x**.
- **wstETH**: $102.3k vs **$2.87M** — **~28x**.
- **tBTC**: $24.3k (current multi-hop via cbBTC) vs **~$921k** across
  Aerodrome pools — **~38x**.
- **SOL**: $39.5k vs **~$826k** on Aerodrome + **~$1.9M** on PancakeSwap V3
  (a new finding, PancakeSwap wasn't in the plan's original candidate list)
  — **~48x** combined.
- **weETH** (~21x), **cbXRP** (~16x combined Aerodrome+PancakeSwap),
  **AAVE** (~4.9x) — smaller but still meaningful gaps, previously flagged
  as "thin" in Phase 5 comments with rough eyeballed numbers, now precisely
  quantified.
- cbBTC, USDe, ezETH: no material gap (already deep on Uniswap, or a dead
  reserve for ezETH) — no action needed.

**Architecture finding, corrects the plan's original assumption:**
Aerodrome is actually **two different products**. The ve(3,3)-style base AMM
(`dex_id: aerodrome`, Curve/Solidly-like, V2-style `Router.sol` with
`Route[]` structs) barely shows up in any of our pairs' real liquidity. The
liquidity that matters is almost entirely in **Aerodrome SlipStream**
(`dex_id: aerodrome_v3`/`aerodrome_slipstream_3`) — a **direct fork of
Uniswap V3 that explicitly preserved the Uniswap V3 interface, including
callbacks** (confirmed via github.com/aerodrome-finance/slipstream and
independent sources). This means integration is much cheaper than the
plan's original framing ("если выбор падёт на Aerodrome, это новый
Solidity-код роутинга") — it's closer to a second router/factory address
than new routing code, since `analysis/calldata_encoder.py`'s existing UniV3
path-encoding helper's calldata format is directly reusable. Verified Base
mainnet addresses: SlipStream Swap Router
`0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5`, Pool Factory
`0xeC8E5342B19977B4eF8892e02D8DAEcfa1315831`, Quoter
`0x254cf9e1e6e233aa1ac962cb9b05b2cfeaae15b0`. PancakeSwap V3 (also a
confirmed Uniswap V3 fork, same low integration cost) is a secondary finding
for SOL/cbXRP specifically — not urgent, worth remembering if Aerodrome
alone proves insufficient for those two.

**Recommendation (research only, no code/config/Solidity changed this
session):** add Aerodrome SlipStream as a **second** swap venue (Uniswap V3
stays primary where already deep — WETH/USDC, cbBTC/USDC, cbBTC/WETH,
USDe/USDC), selected per-swap via the venue-flag pattern the codebase
already uses for Camelot/Fluid split (`core/adapters/base.py:183`,
`profit_simulator`/`swap_venue`). Mandatory for LBTC; high priority for
cbETH/wstETH/tBTC/SOL; medium for weETH/AAVE/cbXRP.

**How to apply:** all three Phase 6 research branches are now closed. Next
session for this track is Phase 6 **implementation** (full execution/
broadcast redesign, plan §6.2) — it can now draw on all three docs. Phase 7
(contract-level: adding the Aerodrome SlipStream router as a second venue in
Solidity, fixing `deploy_protocol_morpho.js:29`'s stale Morpho address)
follows after. Don't re-run this liquidity research from scratch when that
session starts — the addresses and priority table are ready to use, though
liquidity figures should get a quick freshness check first (dexpaprika
numbers move; this snapshot is 2026-08-11).
