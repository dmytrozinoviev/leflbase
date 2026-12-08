---
name: project-le-base-phase6-flashblocks-oev-research-2026-08-11
description: "le-base Phase 6 research (a) closed — Base has no Timeboost/Kairos equivalent: single centralized builder, no public bundle API, OEV-relay is the same Atlas/Chainlink SVR as Arbitrum but weakly captured"
metadata: 
  node_type: memory
  type: project
  originSessionId: 52464f79-0e30-47a7-970b-c4a04879e74e
  modified: 2026-08-11T15:18:28.997Z
---

2026-08-11: closed research-item 1 of Phase 6 in
[[project-le-base-arbitrum-decoupling-plan-2026-08-04]] (§6, "что Base реально
предлагает вместо Timeboost"). Web-research session (no code), written up in
`liquidation_engine_base/docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md`, plan doc
status header + §6 step 1 updated to ✅.

**Key findings:**
- **Flashblocks** (live on Base mainnet since July 2025): 200ms sub-block
  preconfirmations via WebSocket `eth_subscribe`, built by **Flashbots**
  (op-rbuilder + Rollup-Boost sidecar), distribution infra (websocket-proxy,
  Reth fork) run by Base itself. It is a detection/visibility signal, **not an
  auction** — ordering inside a flashblock is still plain fee-based. Explicitly
  **not final**: tail flashblocks have historically been streamed but dropped
  from the final block; Base's own docs warn against depending on the WS stream
  alone. Same discipline as [[feedback-gate12b-poisoning-inclusion-race]]
  (confirm from on-chain event, not cache) applies directly — just a different
  cache source (Flashblocks WS instead of Arbitrum `/feed`).
- **No public builder/bundle API found** — no `eth_sendBundle`-style endpoint,
  no MEV-Boost-style multi-builder marketplace for Base. Base runs a single
  centralized sequencer/builder (Coinbase); Espresso-based shared-sequencing
  decentralization is roadmapped but not live. Flashbots Protect (private RPC
  w/ MEV refunds) is Ethereum-mainnet only, no Base support found.
- **OEV-relay = same Atlas/Chainlink SVR as Arbitrum**, not a separate Base
  mechanism — confirmed via Chainlink's own docs (SVR expanded to Base/
  Arbitrum/BNB via Atlas). This matches [[project-base-precheck-2026-08-03]]'s
  empirical bid-scan (Atlas routes 87.7% of Aave gross but only captures 8.6%
  bid/gross; Morpho 0.1%, Compound 4.9%) — now we know *what* it is, not just
  the observed numbers. UMA Oval exists as a concept but its deployment status
  specifically against Aave/Morpho/Compound Base was not checked (open tail,
  low priority — précheck's low capture ceiling holds regardless of the exact
  relay split).
- "Top-of-block auctions for MEV capture" appears in Flashbots/Base marketing
  copy about rollup-boost/op-rbuilder as a **framework capability**, not
  confirmed as live on Base today — treat as future-watch item, not current
  architecture.

**Architectural implication for Phase 6 implementation (not yet done):**
`services/gattaca_sender.py`, `workers/sniper_loop.py` (Kairos deposit
upkeep), multi-operator Kairos-fire in `sniper_gates.py` have **nowhere to
port to** — confirmed by infrastructure fact, not just analogy. The plan
(§6.2) already called these "не переносится"; this closes the open question.
`sequencer_feed.py`'s role splits across two Base-native sources: the
us-east-1 P2P peer to bootnodes ([[project-base-sequencer-location]]) for
unsafe-block gossip, plus Flashblocks WS for 200ms sub-block visibility —
neither is final, both feed in as "strong but unconfirmed" signals. Priority
inclusion on Base today = plain gas-price competition in one mempool, not a
paid-slot channel — simplifies the broadcast model (no separate "pay for
priority" branch needed, unlike Kairos deposit-and-bid).

**Still open in Phase 6 research** (independent, don't block each other):
(b) public-mempool hypothesis + implications for `svr_bundle_detector.py`
redesign; (c) DEX venue to replace Camelot (Aerodrome vs Uniswap-V3-only,
§6.1 of the plan). Implementation session for Phase 6 itself comes only after
all three research branches close.

**How to apply:** don't re-run this research from scratch if Phase 6
implementation starts — read `FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md` first.
If Base ships a public builder auction/bundle API before that session, this
finding is stale and needs a fresh check (flagged explicitly in the doc as a
fast-moving-framework risk).
