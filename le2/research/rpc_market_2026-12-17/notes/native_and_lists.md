# Native Base endpoints and public RPC list aggregators: keyless Base mainnet (8453) inventory, 17.12.2026

Method: official docs (docs.base.org, status.base.org, docs.cdp.coinbase.com); raw files of DefiLlama/chainlist `constants/extraRpcs.js` (main as of 17.12.2026, last commit 14.12.2026) plus historical versions (01.12.2025, 01.06.2026, 01.10.2026) for removals; ethereum-lists `eip155-8453.json`; third-party probe pages (SwiftNodes test 13.12.2026, OpenChainBench snapshot 17.12.2026, DIA probe 17.12.2026). No live probing from Mac: all statuses below are third-party, so recheck them from le2-base.

## Official / native Base and Coinbase endpoints

### Takeaway
The only native keyless endpoint is HTTP `https://mainnet.base.org`, with `https://mainnet-sequencer.base.org` for sending tx only. Base officially has **no public WebSocket**. Flashblocks WS and preconf were retired with Denim (05.11.2026), and the raw flashblocks WS was shut down on 19.11.2026. CDP Node needs an account (payment method on file since Jan 2026). It is not keyless.

### Cited Findings
- Mainnet RPC is `https://mainnet.base.org`. Tx submission is `https://mainnet-sequencer.base.org`, and the docs say "Use the transaction submission endpoint only to send transactions" and to use the RPC endpoint for everything else. Public endpoints are "free, rate limited, and best effort" and "not suitable for production apps". No numeric limits are published. — [Base docs: Connecting to Base](https://docs.base.org/base-chain/quickstart/connecting-to-base)
- On 08.10.2026, mainnet.base.org stopped serving the `debug`, `trace` and `txpool` namespaces and **lowered the read rate limit** (no numbers given). Announced 01.10, maintenance finished 08.10 at 19:42 UTC. — [status.base.org incident](https://status.base.org/incidents/jrs0dpj60tqz)
- The docs say "WebSocket RPC connections (`eth_subscribe`, `newHeads`, `logs`) are not available on public Base endpoints"; for WS they point to a provider from the Builder Stack. — [Base RPC overview](https://docs.base.org/base-chain/api-reference/rpc-overview.md)
- `base_transactionStatus` (is a tx in the node mempool) is "Not available on the public endpoints". The RPC overview does not mention `base_sendRawTransactionValidity` or any other validity method. — [Base RPC overview](https://docs.base.org/base-chain/api-reference/rpc-overview.md); [Base Flashblocks/apps](https://docs.base.org/base-chain/flashblocks/apps)
- Denim activated on Base Mainnet on 05.11.2026 at 18:00 UTC (Sepolia on 21.10.2026). It brought "a complete canonical block every 200ms", Flashblocks were retired ("Base stopped producing Flashblocks on both networks at activation"), there are no preconfirmed receipts, and `pending` no longer shows preconf state. — [Base docs: Flashblocks apps](https://docs.base.org/base-chain/flashblocks/apps)
- `wss://mainnet.flashblocks.base.org/ws` and `wss://sepolia.flashblocks.base.org/ws` were shut down on 19.11.2026: "connections to them now fail". base/base v1.7.0 removed `RETH_FB_WEBSOCKET_URL`. — [Base docs: Flashblocks apps](https://docs.base.org/base-chain/flashblocks/apps)
- Older docs listed `wss://mainnet-preconf.base.org` as the Flashblocks WS. Current pages no longer mention it, so it was probably retired with Flashblocks. No direct confirmation that it was switched off. — [search summary over docs.base.org](https://docs.base.org/base-chain/api-reference/flashblocks-api/flashblocks-api-overview)
- A secondary source says a wss handshake to mainnet.base.org is refused with 405. — [search summary, basehub/spectrumnodes](https://spectrumnodes.com/blog/base-public-rpc-production) (secondary, not verified)
- `https://developer-access-mainnet.base.org` is still listed in ethereum-lists. DefiLlama removed it between 01.10 and 17.12.2026. SwiftNodes test on 13.12.2026: "chainId fetch failed". — [ethereum-lists eip155-8453.json](https://github.com/ethereum-lists/chains/blob/master/_data/chains/eip155-8453.json); [SwiftNodes test](https://swiftnodes.io/public-rpc/base)
- CDP Node: 10M Billing Units free per month, then $0.50 per million BU. The limit is 7,500 BU per 5 s per project (≈50 rps). Since January 2026 a payment method on file is required. The docs do not mention WS. — [CDP Node overview](https://docs.cdp.coinbase.com/data/node/overview.md)
- The Base "Builder Stack" provider list has no keyless endpoints, only signup offers (CDP credits, Blockmachine first month free, Validation Cloud 2 months or $500, QuickNode $300, GetBlock −50%, NodeOps $500). — [Base docs: node providers / stack partners](https://docs.base.org/base-chain/node-operators/node-providers.md)
- Vibenet (a test network, not mainnet) has public WS at `wss://rpc.vibes.base.org/ws`. — [Base docs: Vibenet](https://docs.base.org/build-on-base/test-on-vibenet) (via search summary)

### Inferences
- Native Base gives us only HTTP polling and tx sending through the sequencer. The official stance rules out a native keyless WS.
- CDP Node is effectively a keyed provider (account plus card). Per the owner's rule it belongs in the later "keyed" stage. Its ≈50 rps per project is a large quota if we get there.
- Since 08.10, mainnet.base.org is weaker for reads (lower limit). It fits as a backup for heads/blocks, not for bulk getLogs.

### Gaps
- Numeric limits for mainnet.base.org before and after 08.10.2026: not published.
- Whether `mainnet-preconf.base.org` (HTTP/WS) still answers at all: no direct statement found. Needs a probe from le2-base.
- Whether CDP Node has wss, and its exact URL format: not covered in the overview.
- The validity method we know from v1 (`base_sendRawTransactionValidity` etc.) is not in the current public RPC overview. Its status on public endpoints is unknown.

## Aggregators: DefiLlama extraRpcs (8453), current list with tracking tags

### Takeaway
As of 17.12.2026, DefiLlama has 34 Base URLs. Only **3 are wss**: publicnode, drpc and pocket. Since autumn the list has picked up new HTTP providers (xrpc.cl, hostdefi, routeme.sh, degenprotocol, blockmachine, daybreak, driftguard, blockvectra). Dead ones are removed (notadegen, omniatech, lava, stackup, callstaticrpc wss, diamondswap, therpc, poolz, hairylabs, keccak, developer-access).

### Cited Findings
Source for all rows: [DefiLlama extraRpcs.js (main)](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js). The "SwiftNodes 13.12" column is from the [SwiftNodes test](https://swiftnodes.io/public-rpc/base): getLogs range, lag behind the best head at test time, and latency from their server.

| URL | tracking | SwiftNodes 13.12 | note |
|---|---|---|---|
| https://xrpc.cl/base | none (Chile, zero-log, IP in memory only) | works, getLogs <1000, 316 ms, state "none" | **new** |
| https://rpc.hostdefi.com/api/rpc/base | limited (relay to a pool of upstreams) | HTTP 403 | new, dead in test |
| https://lb.routeme.sh/rpc/evm/8453 | limited | eth_blockNumber failed | new |
| https://rpc.nodeflare.app/base/public | none | works, **getLogs 10,000+**, archive, 17 ms | new since 2026 |
| https://mainnet.base.org | — | works, <1000, 94 ms | native |
| https://li-fi-base.intustechno.workers.dev/rpc | — | rate limited | LI.FI proxy |
| https://base.public.blockpi.network/v1/rpc/public | limited | works, 1000, archive, 39 ms | OpenChainBench excludes it |
| https://public.1rpc.io/base | none | works, <1000, 232 ms | the old `1rpc.io/base` is replaced by `public.1rpc.io` |
| https://base-public.nodies.app | limited | works, <1000, 110 ms | already used |
| https://base.meowrpc.com | none | works, <1000, 398 ms | 500 for us on 17.12 |
| https://base-mainnet.public.blastapi.io | limited | works, <1000, 122 ms | already used |
| https://base.gateway.tenderly.co | yes | rate limited | already used |
| https://gateway.tenderly.co/public/base | yes | rate limited | OpenChainBench: 100% success, p50 94 ms |
| https://base-rpc.publicnode.com | none | works, **10,000+**, archive, 18 ms | already used |
| **wss://base-rpc.publicnode.com** | none | **streams** (first head 21 ms) | the only working wss |
| https://base.api.onfinality.io/public | limited | works, <1000, "recent only" | 429 for us |
| https://base-mainnet.gateway.tatum.io | yes | rate limited | |
| https://api.zan.top/base-mainnet | limited | works, <1000, but 118 blocks behind | methods closed for us |
| https://rpc.numa.network/base | yes | timeout | |
| https://rpc.owlracle.info/base/70d38ce1826c4a60bb2a8e05a6c8b20f | limited | HTTP 401 | key embedded in the URL |
| https://base.api.pocket.network | none | works, **10,000+**, recent only, 26 ms | **new candidate** |
| **wss://base.api.pocket.network** | none | WS does not stream / connection failed | added between 06.10 and 10.2026 |
| https://base.rpc.blxrbdn.com | yes (bloXroute) | works, **10,000+**, archive, only 15 blocks behind | candidate; tracking=yes |
| https://api-base-mainnet-archive.n.dwellir.com/2ccf18bf-2916-4198-8856-42172854353c | limited | works, <1000, 0 blocks behind, 30 ms | key embedded in the URL (public) |
| https://base.drpc.org | none | rate limited | already used |
| **wss://base.drpc.org** | none | "Public endpoint rate limit reached; paid plan required" | |
| https://base.rpc.sentio.xyz | limited | works, <1000, archive | candidate |
| https://rpc.swiftnodes.io/rpc/base | limited | works, keyless **2 req/s** | ws `wss://rpc.swiftnodes.io/ws/base`: subscriptions need a key |
| https://rpcfree.com/base-rpc | limited (Etox, Cloudflare) | no answer (HTTP 200 empty) | site: 10 rps, 333,333 CU/day; "paused", answers served via dRPC ([rpcfree](https://rpcfree.com/base-rpc)) |
| https://rpc.degenprotocol.io/base | none | works, **10,000+**, archive, 28 ms | **new candidate** |
| https://rpc-base.blockmachine.io | none (IP kept ≤2 min) | works, 1000, recent only | keyless: 60 RU/min per IP (≈1 rps); see wss below |
| https://base.daybreak-rpc.network | limited (14 days) | works, 1000, 20 ms | new |
| https://rpc.driftguard.live/base | none | works, <1000, archive | new (since 18.11.2026) |
| https://api.blockvectra.com/v1/base_mainnet/public | limited (Cloudflare) | works, <1000, 19 ms | new (since 14.12.2026) |

Removed from DefiLlama for 8453 (present in 01.10.2026 or earlier versions, gone on 17.12.2026), from diffs of historical versions of [extraRpcs.js](https://github.com/DefiLlama/chainlist/commits/main/constants/extraRpcs.js). One of them was removed by commit da0940b7 on 02.12.2026, "remove a dead RPC endpoint for Base (8453)":
- https://developer-access-mainnet.base.org
- https://base-mainnet.diamondswap.org/rpc
- https://rpc.notadegen.com/base
- https://public.stackup.sh/api/v1/node/base-mainnet
- https://base.rpc.subquery.network/public (gone by 06.2026)
- **wss://base.callstaticrpc.com** (the only "foreign" wss in older lists, removed)
- https://endpoints.omniatech.io/v1/base/mainnet/public
- https://base.lava.build
- https://base.therpc.io (the therpc.io domain expired, commit 23.11.2026)
- https://rpc.poolz.finance/base
- https://rpcbase.hairylabs.io/rpc
- https://base-rpc.keccak.io
- base.llamarpc.com does not appear in extraRpcs (in either the 12.2025 or the 12.2026 versions)

### Inferences
- In the aggregators, wss for Base is almost nonexistent. Of 3 wss, only publicnode works. drpc wss is cut on the free tier, and pocket wss was not streaming on 13.12.
- New HTTP candidates for **spreading getLogs load**, by probe: nodeflare, degenprotocol and pocket (getLogs 10k+); blxrbdn (10k+, low lag, but tracking=yes); blockvectra, daybreak, xrpc.cl, driftguard, sentio and dwellir-public (<1000). Next step: probe from le2-base with our methods (getLogs with 10+ addresses, 15-block window, batch) and measure 429s.
- "Behind best head" in the SwiftNodes test is a snapshot. The large lags (100+ blocks at 200 ms = 20+ s) may be caching or load balancers. Measure lag ourselves.

### Gaps
- Real per-IP limits for most new providers are not published (exceptions: blockmachine 60 RU/min, swiftnodes 2 rps, rpcfree 10 rps).
- Whether the new providers have undocumented wss (e.g. `wss://rpc.nodeflare.app/...`, `wss://rpc.degenprotocol.io/...`): not found in sources. Only a probe can tell.

## Aggregators: ethereum-lists, chainlist.org and others

### Takeaway
ethereum-lists adds providers that DefiLlama does not have, including one more wss (`wss://base-rpc.blockreq.com/v1/rpc/public`) and `wss://base.gateway.tenderly.co`. The best new wss candidate outside the lists is **`wss://rpc-base.blockmachine.io`** (keyless, but ≈1 rps per IP). Among newer HTTP endpoints: `api.willow.tech` (OpenChainBench #1 by latency) and `base-pokt.nodies.app`.

### Cited Findings
- ethereum-lists `eip155-8453.json` (rpc): `https://mainnet.base.org/`, `https://developer-access-mainnet.base.org/`, `https://base.gateway.tenderly.co`, **`wss://base.gateway.tenderly.co`**, `https://base-rpc.publicnode.com`, `wss://base-rpc.publicnode.com`, `https://rpcfree.com/base-rpc`, `https://rpc.baseazul.dev`, `https://rpc.satelink.network/rpc/base`, `https://xrpc.cl/base`, `https://base-rpc.blockreq.com/v1/rpc/public`, **`wss://base-rpc.blockreq.com/v1/rpc/public`**, `https://base.daybreak-rpc.network`, `https://rpc.swiftnodes.io/rpc/base?key=${SWIFTNODES_API_KEY}`, `https://api.blockvectra.com/v1/base_mainnet/public`. — [ethereum-lists](https://raw.githubusercontent.com/ethereum-lists/chains/master/_data/chains/eip155-8453.json)
- SwiftNodes test 13.12.2026: `base-rpc.blockreq.com` HTTP works (getLogs 1000, 127 ms); `rpc.baseazul.dev` works (1000, archive, 187 ms); `rpc.satelink.network` HTTP 404; `wss://base.gateway.tenderly.co` "Connection failed". The blockreq wss was not tested. — [SwiftNodes](https://swiftnodes.io/public-rpc/base)
- chainlist.org/chain/8453 renders its list in the browser (merging extraRpcs and ethereum-lists). The static page has no rows. — [chainlist.org](https://chainlist.org/chain/8453)
- Blockmachine keyless: HTTP `https://rpc-base.blockmachine.io`, **WS `wss://rpc-base.blockmachine.io`**, no key or signup; 60 RU/min per IP over HTTP (every method 1 RU, getLogs included), up to 22 concurrent WS connections, getLogs up to 10,000 blocks, no archive, no monthly cap. The page does not say whether eth_subscribe is supported. — [blockmachine public endpoints](https://blockmachine.io/public-rpc-endpoints)
- OpenChainBench (snapshot 17.12.2026 06:07 UTC, public endpoints probed every 60 s): `https://api.willow.tech/v1/rpc/8453/public` p50 28 ms, 99.98%; publicnode 79 ms, 100%; drpc 88 ms, **85.71%**; `gateway.tenderly.co/public/base` 94 ms, 100%; mainnet.base.org 104 ms, 100%; **`https://base-pokt.nodies.app`** 133 ms, 99.95%. Excluded: Ankr, NodeReal, 1RPC (delisted 09.07.2026), gateway.fm, LlamaRPC, BlockPI, OmniaTech, Alchemy demo; Blink delisted 07.2026. — [OpenChainBench Base](https://openchainbench.com/benchmarks/base-rpc)
- DIA probe (17.12.2026 00:53 UTC): mainnet.base.org 134 ms, publicnode 72 ms and tenderly 30 ms all responding. Both wss (publicnode, tenderly) are "Not checked". — [DIA Base RPCs](https://www.diadata.org/map/web3-builder-hub/base-rpcs/)
- free-rpc-map (19.09.2026): 6 HTTP endpoints (mainnet.base.org, publicnode, drpc, `1rpc.io/base`, meowrpc, tenderly), no wss; BlockPI and Omnia were returning 521 at the time. — [filip-study/free-rpc-map](https://github.com/filip-study/free-rpc-map)
- Chainstack's article (updated 06.11.2026) gives only mainnet.base.org as keyless, and Chainstack's own WS needs a token. — [Chainstack](https://chainstack.com/how-to-get-base-public-rpc-endpoint/)
- Excluded by owner rule: Ankr (`rpc.ankr.com/base`, needs a key per free-rpc-map) and the Alchemy demo/paid endpoints.

### Inferences
- Full list of **wss candidates to probe** (eth_subscribe newHeads and logs) from le2-base:
  1. `wss://base-rpc.publicnode.com`: works (already in use).
  2. `wss://rpc-base.blockmachine.io`: keyless per the provider's docs; ≈1 rps HTTP, 22 WS connections. Subscriptions are probably cheap; check whether logs/newHeads work.
  3. `wss://base-rpc.blockreq.com/v1/rpc/public`: in ethereum-lists, never tested.
  4. `wss://base.api.pocket.network`: in DefiLlama, not streaming on 13.12; recheck.
  5. `wss://base.gateway.tenderly.co`: connect failed on 13.12 (and 429 for us since 17.12 04:37).
  6. `wss://base.drpc.org`: free tier closed ("paid plan required").
  7. `wss://rpc.swiftnodes.io/ws/base`: subscriptions need a key.
  8. Dead or retired: `wss://base.callstaticrpc.com`, `wss://mainnet.flashblocks.base.org/ws`, `wss://mainnet-preconf.base.org`, wss to mainnet.base.org (405).
- Patterns the providers do **not** document (guesses, for probing only, not facts): WS on the same host as HTTP for nodeflare, degenprotocol, xrpc.cl, blockvectra, daybreak, driftguard, willow, nodies (`wss://base-public.nodies.app`, `wss://base-pokt.nodies.app`), blastapi (`wss://base-mainnet.public.blastapi.io`), onfinality (`wss://base.api.onfinality.io/public-ws`), 1rpc (`wss://1rpc.io/base`). Probing these takes a few seconds per URL.
- New HTTP endpoints outside the lists: `api.willow.tech/v1/rpc/8453/public`, `base-pokt.nodies.app` (a second nodies host), `public.1rpc.io/base`.

### Gaps
- No other aggregators were read separately (comparenodes, rpc.info, ethereumnodes, rpclist). They mostly mirror chainlist/extraRpcs, so finding new wss there is unlikely, but not verified.
- No source confirms eth_subscribe "logs" for any keyless Base wss except publicnode (the SwiftNodes test checked heads only).
- Limits for willow.tech and base-pokt.nodies.app are not published.
