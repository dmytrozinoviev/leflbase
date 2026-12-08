---
name: project-le-base-phase6-public-mempool-hypothesis-2026-08-11
description: "le-base Phase 6 research (b) closed — 'Base has a public mempool' hypothesis from the original audit was checked and is FALSE; OP Stack (Base included) has no P2P tx gossip, svr_bundle_detector.py does not need a strategy redesign"
metadata: 
  node_type: memory
  type: project
  originSessionId: 52464f79-0e30-47a7-970b-c4a04879e74e
  modified: 2026-08-11T15:24:16.706Z
---

2026-08-11: closed research-item 2 of Phase 6 in
[[project-le-base-arbitrum-decoupling-plan-2026-08-04]] (§6, "проверить заново
гипотезу 'на Base публичный мемпул'"). Same session as
[[project-le-base-phase6-flashblocks-oev-research-2026-08-11]] (research a),
written up in `liquidation_engine_base/docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`.

**Finding: the original grep-audit's claim was wrong, and this session's job was
specifically to catch that** (plan doc had already flagged it as "mentioned in
the audit as fact", i.e. unverified, not to be trusted blindly):

- OP Stack made a **deliberate architectural decision at Bedrock (2022)** to
  drop P2P gossip of pending transactions — confirmed via
  github.com/ethereum-optimism/optimism#3204 and independent 2026 sources.
  Reason stated explicitly: anti-MEV/anti-front-running. Base has one
  sequencer (Coinbase); the sequencer's txpool is private, RPC submission is
  the only entry point. `sendRawTransactionConditional` (OP Stack feature)
  reinforces this — conditional txs are explicitly tied to the single builder
  they're sent to and NOT gossiped between peers.
- Red herring caught and resolved: Alchemy/QuickNode/Chainnodes document
  `newPendingTransactions` support "for Base." Alchemy's own docs clarify:
  "you will only get pending transactions in **Alchemy's own mempool**." On
  Ethereum L1 this caveat is nearly meaningless (Alchemy's local mempool is
  fed by P2P gossip from thousands of peers, so it ≈ the global mempool). On
  Base, with P2P gossip architecturally absent, "Alchemy's mempool" can only
  contain transactions submitted **through Alchemy's own endpoint** —
  competitor liquidation bids submitted via a different provider are
  invisible. The subscription name is inherited from the L1 API; the Base
  semantics are quietly different. Don't trust this as real mempool
  visibility without re-checking this caveat for any future rollup.
- Flashblocks (already covered in research a) is the only real
  pre-confirmation signal on Base, and it's categorically different from a
  mempool: it shows what the sequencer **already decided to include**
  ~200ms early, not a pool of competing unconfirmed claims to snipe from.
  Base gives bots no channel to see a competitor's bid and beat it before
  inclusion — structurally closer to Arbitrum (no public pre-confirm space)
  than the original audit assumed.

**Correction applied to the plan doc** (`docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md`,
§6 table row + §6.2 "не переносится" section, both struck through and
corrected inline, plus the "как подходить к сессии" checklist item 2 marked
done): `analysis/svr_bundle_detector.py` (259 lines, detects OEV bundles by
scanning confirmed blocks for AnswerUpdated+LiquidationCall co-occurrence,
originally built for "no public mempool" Arbitrum) does **NOT** need a
strategy redesign — the "no mempool" premise holds on Base too. Downgraded
from CORE_REWRITE_NEEDED to **data-only port** (Base addresses, mostly done
in Phase 5) **+ optional Flashblocks speed-up** (same post-hoc co-occurrence
detection, just at 200ms sub-block granularity instead of waiting for full
2s blocks). This shrinks Phase 6 implementation scope versus what the
original 2026-08-04 audit estimated.

**How to apply:** if a future session second-guesses this and starts
redesigning `svr_bundle_detector.py`'s detection strategy from scratch
("Base has a mempool, right?") — it doesn't, this was checked. Only reopen
this if OP Stack ships a protocol-level change to tx-pool gossip (would be a
major, publicly announced architecture change, not a quiet update).

**Phase 6 research status after this session:** (a) flashblocks/OEV-relay ✅,
(b) public mempool ✅ (this memory), (c) DEX venue vs Camelot — still open,
independent, doesn't block anything else. Implementation session comes after
(c) closes.
