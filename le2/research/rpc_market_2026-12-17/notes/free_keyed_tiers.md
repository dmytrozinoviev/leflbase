# Free keyed tiers (signup + key, no payment) of RPC providers for Base mainnet (8453) — list "for later"

Research date: 2026-12-17. Sources are pricing pages / docs fetched on this date unless marked. Many pricing pages
render plan tables with JS, so some checkmarks (WS, archive) could not be read — those are listed as gaps, not guessed.

Load reference used for the inferences below (from project notes, not from the web): Base block ≈ 200 ms after Denim
(≈ 432 000 blocks/day); the le2 engine watches ≈ 160 addresses; the chain bench saw ≈ 22 700 events in 4 500 blocks
(≈ 5 events/block → ≈ 2.2 M log events/day); target getLogs polling after the 17.12 fix ≈ 1 req/s (≈ 86 400 req/day,
≈ 2.6 M req/month).

## Q1. Which free tiers give WS on Base with logs subscriptions, and what does a subscription/event cost?

### Takeaway
Several free tiers nominally include WS (Alchemy, Infura, Chainstack, GetBlock, Dwellir, OnFinality, dRPC — observed),
but every one meters each pushed event, so a full-time `logs` subscription over ≈ 160 addresses on 200 ms blocks burns
the monthly free quota in hours-to-a-day. Free keyed WS is usable only as a short-lived or narrow backup, not as the
main logs stream.

### Cited Findings
- **Alchemy Free**: 30M CU/month, 300 CU/s (≈ 15 req/s), 5 apps — [Alchemy pricing](https://www.alchemy.com/pricing). A support article (updated 25.08.2026) instead says 500 CU/s app-wide; pricing-plans docs say 300 CU/s — conflicting, [Alchemy throughput](https://alchemy.com/docs/reference/throughput), [pricing plans](https://alchemy.com/docs/reference/pricing-plans).
- Alchemy CU costs: `eth_getLogs` 60, `eth_call` 26, `eth_blockNumber` 10, `eth_subscribe` 10; WS subscription data billed by bandwidth at **0.04 CU/byte** (typical event ≈ 1 000 bytes ≈ 40 CU) — [Alchemy CU costs](https://www.alchemy.com/docs/reference/compute-unit-costs), [How are websockets priced](https://alchemy.com/support/how-are-websockets-priced).
- Alchemy Free WS: Chainstack's 02.12.2026 comparison lists "Yes, 100 connections" — [Chainstack free RPC comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/) (third-party; not confirmed on Alchemy's own page because the table checkmarks did not render).
- Project memory: Alchemy Flashblocks WS previously burned 27–31M CU (≈ a whole free month) — owner bans paid Alchemy; free tier only.
- **Infura (MetaMask Developer) Core/free**: 1 API key, "Full archive data", Base listed; quota inconsistent on the page itself — table says 3M credits/day and 500 credits/s, FAQ says 6M/day and 2 000 credits/s — [Infura pricing](https://www.infura.io/pricing). Chainstack comparison (02.12.2026) uses 3M/day, 500/s, WS yes — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- Infura credit costs: `eth_call` 80, `eth_getLogs` 255, `eth_blockNumber` 80, `eth_getBlockByNumber` 80, `eth_subscribe` 5; subscription events: **`logs` 300 credits, `newHeads` 50 credits, charged per block**; L2 methods fall back to Ethereum cost, default 80 — [Infura credit cost](https://docs.infura.io/get-started/pricing/credit-cost.md). WS connections are cut once the daily limit is reached — [MetaMask docs via search](https://docs.metamask.io/services/get-started/pricing/).
- **Chainstack Developer (free)**: 3M RU/month, 25 RPS, 1 project, WS yes, "1 RU per API request regardless of method" (2 RU on archive), no archive on Developer, overage $20/1M RU — [Chainstack pricing](https://chainstack.com/pricing/). Each WS push counts as a request — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/). "No credit card required" (same source).
- **dRPC Free**: 50M CU per 30 days, ≈ 2.5M requests/month, 25 RPS, "public nodes only" — [dRPC pricing](https://drpc.org/pricing). All methods flat 20 CU; **WS subscription and each notification cost 20 CU** — [dRPC compute units](https://drpc.org/docs/pricing/compute-units). WS on free: docs say no, observed yes (02.12.2026) — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/). Dwellir claims dRPC free enforces 120 000 CU/min per IP — [Dwellir rate limits blog](https://www.dwellir.com/blog/rpc-provider-rate-limits-rps-compared) (competitor source).
- **GetBlock Free**: 50 000 CU/day (no rollover), 20 RPS, 2 access tokens, WS yes, no archive; getLogs "costs more" (no number) — [GetBlock pricing.md](https://getblock.io/pricing.md). Chainstack notes GetBlock pages disagree on WS/archive — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- **Dwellir Free**: 100 000 responses/day, 20 RPS, WS on same URL, 1 credit per response incl. each WS response — [Dwellir Base page](https://www.dwellir.com/networks/base); free plan reported to exclude `eth_getLogs` and trace/debug — [Dwellir blog](https://www.dwellir.com/blog/best-base-rpc-providers-2026) (pricing doc page failed to load).
- **OnFinality Free key**: 400 000 responses/day, up to 40/s, method weights apply, WS responses count — [OnFinality Base](https://onfinality.io/networks/base), [OnFinality pricing](https://onfinality.io/en/pricing).
- **NodeReal MegaNode Free**: 10M CU/month shared across account, 150 CUPS per key, 3 keys — [NodeReal pricing plan](https://docs.nodereal.io/docs/pricing-plan); WS billed 0.04 CU/byte; Base WS not confirmed (skill page lists WS on BSC/opBNB/ETH/OP only) — [NodeReal CUPS](https://docs.nodereal.io/docs/cups-rate-limit), search summary; no card needed (search summary).
- **BlockPI**: Base page lists WS on mainnet, endpoint `https://base.blockpi.network/v1/rpc/<KEY>` — [BlockPI Base](https://blockpi.io/chain/base); free-plan RU numbers not published on pricing page — [BlockPI pricing](https://blockpi.io/pricing).
- **CDP (Coinbase Developer Platform) Node**: 10M billing units/month free, average call ≈ 30 BU (≈ 333k calls/month), 7 500 BU per 5 s per project (≈ 50 rps), overage $0.50/1M BU; **from January 2026 a payment method on file is required** — [CDP rate limiting](https://docs.cdp.coinbase.com/node/docs/rate-limiting). WS not mentioned in docs found.
- **QuickNode**: no permanent free plan; 1-month trial: 10M credits, 15 req/s, 1 endpoint, archive, no overage, no card (per Chainstack) — [QuickNode pricing.md](https://www.quicknode.com/pricing.md); getLogs 5 blocks on trial — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- **Tenderly**: Free plan is "UI access, no API access" — Node RPC is a sales-scoped product — [Tenderly pricing](https://tenderly.co/pricing). (Project memory: Tenderly WS 429 since 17.12 04:37 on whatever we use now.)

### Inferences
- Event cost × our event rate (≈ 2.2M log events/day, 432k blocks/day):
  - Alchemy: ≈ 2.2M × ~40 CU ≈ 88M CU/day vs 30M CU/month → quota gone in ≈ 8 h. Not viable full-time.
  - Infura: `logs` 300 credits **per block** → ≈ 130M credits/day vs 3M/day (or 6M) → gone in ≈ 30–60 min. Even `newHeads` alone (50/block) ≈ 21.6M/day — over quota. Infura free WS is unusable on 200 ms Base.
  - dRPC: 20 CU × 2.2M ≈ 44M CU/day vs 50M/30 days → ≈ 1 day per month.
  - Chainstack: each push = 1 RU → ≈ 2.2M RU/day vs 3M/month → ≈ 1.4 days.
  - Dwellir 100k/day, OnFinality 400k/day, GetBlock 50k CU/day: minutes to a few hours.
- Conclusion: keyed-free WS can only be a narrow fallback (e.g. a newHeads-only or small-address subscription for a few hours), or rotation would require many accounts (see Q3). The main logs stream must stay on keyless WS / HTTP polling.

### Gaps
- WS connection limits per free tier: only Alchemy (100, third-party) found; none for others.
- Base-specific WS on NodeReal, CDP, Nodies, Lava not confirmed.
- BlockPI free daily RU and per-method RU not published on pages fetched.
- Moralis per-event WS cost not found; Moralis says no self-serve free plan now (see Q3 notes).

## Q2. Which allow large eth_getLogs (many addresses, wide block range)?

### Takeaway
Our need is narrow-range (tip-near, ~10–100 blocks) with many addresses, polled ≈ 1/s. Block range is not the
binding constraint for most; the binding constraint is per-request cost × 86 400 req/day. Chainstack Developer
(1 RU flat, 100 blocks, but `fromBlock` must be within 127 blocks of tip) and dRPC (20 CU flat) are the only free
tiers whose quota arithmetic fits ~1 req/s polling; Alchemy (10 blocks free, 60 CU) and Infura (255 credits) do not.

### Cited Findings
- Alchemy Free: getLogs **10-block** range — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/); Alchemy itself says only "small" on free; PAYG = 10 000 blocks or ≤ 10 000 logs / 150 MB — [Alchemy support](https://support.alchemy.com/articles/1883074130-why-do-i-see-a-free-tier-error-when-calling-eth-getlogs-with-a-large-block-range). No address limit stated.
- Infura: no block cap; max 10 000 results and **5 000 parameters** (relevant for address arrays) — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/). Cost 255 credits/call — [Infura credit cost](https://docs.infura.io/get-started/pricing/credit-cost.md).
- Chainstack Developer: **100 blocks**/request (paid 10 000); on most EVM chains a Developer request with `fromBlock` ≥ 127 blocks behind tip returns `-32002` (no archive) — [Chainstack getLogs limitations](https://docs.chainstack.com/docs/understanding-eth-getlogs-limitations.md). 1 RU flat per call — [Chainstack pricing](https://chainstack.com/pricing/).
- dRPC Free: 100 blocks observed; docs cap 10 000 entries — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/). Project's own 17.12 probe from le2-base already set dRPC to 100 blocks (commit fd995ac).
- BlockPI: 1 024 blocks without filters; 5 000 blocks with address or topic — [BlockPI best practices](https://docs.blockpi.io/basic-tutorials/api-key/best-practices) (plan not specified).
- QuickNode trial: 5 blocks — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/); paid plans 10 000 — [QuickNode support](https://support.quicknode.com/hc/en-us/articles/10258449939473-Understanding-the-10-000-Block-Range-Limit-for-querying-Logs-and-Events).
- Tatum Free: 10 000 blocks but only 100K **lifetime** credits, 3 RPS, and `eth_call` blocked on free — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- 1RPC: 50 blocks observed; public 200 req/day, free key 1 000 req/day; WSS refused — [Chainstack comparison](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- Dwellir Free: getLogs reportedly excluded — [Dwellir blog](https://www.dwellir.com/blog/best-base-rpc-providers-2026).
- Ankr: EXCLUDED by owner rule (for reference only: Chainstack lists 3 000 blocks, WS Premium-only).

### Inferences (at ≈ 86 400 getLogs/day ≈ 2.6M/month)
- Chainstack Developer: 2.6M RU vs 3M RU/month → fits **one** full-time poller with ≈ 13% headroom, nothing else on that key. 25 RPS fine.
- dRPC Free: 86 400 × 20 = 1.73M CU/day ≈ 52M/30 days vs 50M → just over; fits ≈ 0.95 req/s. Per-IP limit (if true) means one server = one budget regardless of keys.
- Alchemy Free: 86 400 × 60 = 5.2M CU/day → 30M lasts ≈ 6 days; 10-block range also tight at 200 ms blocks (10 blocks = 2 s).
- Infura: 86 400 × 255 = 22M credits/day vs 3M → ≈ 3 h/day.
- CDP: ≈ 11k calls/day budget → ≈ 0.13 req/s; and requires a payment method since Jan 2026 (fails "no card").
- NodeReal: 10M CU/month — CU weight for getLogs not found; if ~50 CU like peers, ≈ 0.08 req/s.
- GetBlock 50k CU/day: well below 1 req/s for getLogs.
- OnFinality 400k/day with weights: up to ≈ 4.6 req/s if getLogs weight = 1; weight unknown — worth a test.

### Gaps
- Address-count limits per request: none of the providers publish one except Infura's 5 000 parameters; our 160 addresses vs publicnode's 10 is the known pain — must be probed per provider from le2-base.
- OnFinality and BlockPI per-method weights for getLogs not found.
- GetBlock getLogs CU weight not found ([CU doc](https://docs.getblock.io/getting-started/plans-and-limits/what-counts-as-a-cu) not fetched).

## Q3. Which free tiers allow multiple accounts/keys (rotation) per ToS? + status of remaining providers

### Takeaway
Multiple **keys inside one account** are allowed on several free tiers, but quota is per account (keys only split
rate limit). No ToS text explicitly permitting multiple free accounts was found; multi-account rotation should be
assumed against ToS / abuse rules unless verified. Several listed providers are dead, trial-only or paid-only.

### Cited Findings
- Keys/apps per free account: Alchemy 5 apps (one 30M CU pool) — [Alchemy pricing](https://www.alchemy.com/pricing); Infura 1 key — [Infura pricing](https://www.infura.io/pricing); NodeReal 3 keys, monthly CU shared across keys, each key has own 150 CUPS — [NodeReal pricing plan](https://docs.nodereal.io/docs/pricing-plan); GetBlock 2 access tokens — [GetBlock pricing.md](https://getblock.io/pricing.md); Chainstack 1 project — [Chainstack pricing](https://chainstack.com/pricing/); QuickNode trial 1 endpoint — [QuickNode pricing.md](https://www.quicknode.com/pricing.md); Envio HyperSync free: one token at a time, each valid 14 days, max 5 per organisation ever — [Envio HyperSync pricing](https://envio.dev/pricing/hypersync).
- Multi-account ToS: no source found for any provider (Alchemy ToS search returned nothing specific).
- **Blast API (Bware Labs)**: shut down ≈ 31.10.2025 after Alchemy acquired Bware — [Bware sunset notice](https://bwarelabs.com/blog/important-blastapi-sunsetting-keep-your-apps-running-on-alchemy-2), [BeInCrypto](https://beincrypto.com/blast-api-shutdown-web3-architecture-nownodes). Dead.
- **Grove (Pokt portal)**: company closed July 2026, rpc.grove.city no longer resolves; traffic moved to Pocket Network free public endpoints (Nov 2025) — [Chainstack migration guide](https://docs.chainstack.com/docs/migrating-from-grove-to-chainstack.md). Historical free tier 250k → 100k relays/day, 30 rps (undated) — [Pokt forum](https://forum.pokt.network/t/pup-9-gigachad-pocket-portal-free-tier/1205), [Grove rebrand post](https://medium.com/decentralized-infrastructure/pocket-network-inc-rebrands-to-grove-858e1880ca4a). Keyed tier dead; Pocket public endpoints belong to the keyless research.
- **Moralis**: current docs say no self-serve free plan (trial on request); older page shows 40 000 CU/day — [Moralis RPC pricing](https://docs.moralis.com/rpc-nodes/pricing). Base endpoints exist (`site1.moralis-nodes.com/base/`) — [Moralis Base](https://docs.moralis.com/rpc-nodes/base-json-rpc-api).
- **NOWNodes**: free "Start" plan is 1 month (FAQ); Product Hunt claims 20 000 req/day — conflicting — [NOWNodes FAQ](https://nownodes.io/faq).
- **Tatum**: free forever with limited RPS; Chainstack lists 100K lifetime credits, 3 RPS, `eth_call` blocked — [Tatum pricing](https://tatum.io/pricing), [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/). Useless for us.
- **Validation Cloud**: free tier 50M CU/month (older Medium post); Base not confirmed — [Validation Cloud Medium](https://medium.com/validation-cloud/node-api-updated-pricing-compute-unit-pricing-for-limitless-scalability-25693bc45275).
- **Nodies**: free plan ≈ 4M requests/month, low rate limit (third-party review); Base supported via Nodies DLB with free public endpoints — [itechguides](https://www.itechguides.com/products/nodies/review/), [Base node providers](https://docs.base.org/base-chain/node-operators/node-providers.md), [Nodies pricing docs](https://docs.nodies.app/rpc-services/pricing-plans). WS on Base not confirmed. (Already in our keyless map since 17.12.)
- **Lava**: still alive; free gateway account with "freemium rate limits", Base listed — [Lava access plans](https://docs.lavanet.xyz/rpc-api-access-plans), [Lava gateway](https://docs.lavanet.xyz/gateway-endpoints); numbers not published.
- **Envio HyperSync/HyperRPC**: free tier, no monthly volume cap, "fair-use" per-minute rate limit (no number), 14-day tokens, 82+ chains (Base named only for traces add-on) — [Envio HyperSync pricing](https://envio.dev/pricing/hypersync), [Envio tokens](https://docs.envio.dev/docs/HyperSync/api-tokens.md). Not JSON-RPC getLogs (HyperRPC is partial); latency to tip unknown — good for backfill, not hot path.
- **Tenderly**: Free = UI only, no API — [Tenderly pricing](https://tenderly.co/pricing).
- **Ankr**: EXCLUDED (owner rule). **Alchemy**: free tier only; paid banned by owner; history of 27–31M CU burn on Flashblocks WS.

### Inferences
- Within-account keys don't add quota (NodeReal states it explicitly; Alchemy apps share the 30M pool). Rotation to multiply quota would need multiple accounts → not supported by any ToS found; treat as risky (bans, IP correlation — dRPC limit reportedly per IP anyway).
- Realistic "later" shortlist for a keyed-free layer: Chainstack Developer (1 RU flat — best for 1 req/s getLogs), dRPC free key (20 CU flat, same infra as keyless dRPC but separate budget), OnFinality free key (400k/day, 40/s, needs weight test), Alchemy free (only for occasional eth_call / cold reads, not WS/logs), BlockPI free (needs numbers), Lava (needs numbers). Infura, GetBlock, Dwellir, CDP, NodeReal: too small or wrong metering for our rate.

### Gaps
- No ToS clause found on multiple free accounts for any provider.
- Allthatnode, Zeeve, RPCFast, Unifra, 1RPC paid tiers: not researched within budget (1RPC free key 1 000 req/day only, per Chainstack). Allthatnode has a pricing page at [allthatnode.com/pricing.dsrv](https://www.allthatnode.com/pricing.dsrv) — not fetched.
- 2025–2026 changes confirmed: Blast API shutdown (10.2025), Grove closure (07.2026), QuickNode free → trial only + flat-rate RPS (03.2026, third-party), CDP payment method required (01.2026), Moralis self-serve free removed (date unknown). Alchemy free throughput 300 vs 500 CU/s unresolved.
