---
name: RPC Cold Pool Architecture (post-audit 2026-04-07 FIX-N5)
description: Cold pool config with 11 providers, all fixes after 22M CU incident, FIX-N5 expanded free pool
type: project
---

Cold pool audited twice: 2026-04-06 (12M CU sticky bug) and 2026-04-07 (22M CU — 4 root causes fixed + pool expanded).

**Why:** Total 22M CU from: (1) _http_price_worker always polling Alchemy every 30s even when WS healthy, (2) publicnode/1rpc/QuickNode FREE daily quota exhaustion causing cold pool cascade to Alchemy-cold, (3) keepalive double-ping, (4) rpc_monitor probing Alchemy EXEC_PRECHECK.

**How to apply:** Reference when debugging Alchemy CU spikes, cold pool behavior, or RPC routing issues.

## Current cold pool config (services/rpc_cold_pool.py) — 11 providers
Priority order (always searched from index 0 — FIX-C1):
1. arb1         = ARB_RPC_NATIVE      — free, unlimited getLogs, PRIMARY
2. Ankr         = ARB_RPC_ANKR        — free, no key, ~3.5k getLogs, NO daily quota
3. dRPC         = ARB_RPC_DRPC        — free, no key, 10k getLogs, 210M CU/30d
4. Pocket       = ARB_RPC_POCKET      — free, no key, decentralized, unlimited (may throttle)
5. OMNIA        = ARB_RPC_OMNIA       — free, no key, ~100K req/day
6. gateway.fm   = ARB_RPC_GATEWAY_FM  — free, opt-in (DNS must resolve)
7. llamarpc     = ARB_RPC_LLAMARPC    — free, opt-in (DNS must resolve)
8. publicnode   = ARB_RPC_PUBLICNODE  — free, 50k getLogs, daily quota ~6h
9. 1rpc         = ARB_RPC_1RPC        — free, 10k getLogs, daily quota ~6h
10. QuickNode   = ARB_RPC_QUICKNODE   — paid FREE plan (⚠️ NEEDS upgrade to Build $9/mo)
11. Alchemy-cold = ARB_RPC_COLD       — paid, LAST RESORT, ~0 CU/day target

Slot rate: 2 req/s (acquire_cold_slot). Cooldown: 60s (arb1=120s).
All-cooled backoff: min(remaining+1, 30s).

## Free URLs (hardcoded defaults, no key needed)
- Ankr:   https://rpc.ankr.com/arbitrum
- dRPC:   https://arbitrum.drpc.org
- Pocket: https://arb-one.api.pocket.network
- OMNIA:  https://endpoints.omniatech.io/v1/arbitrum/one/public

## All fixes applied
- FIX-C1: always search from index 0 ✓
- FIX-C2..C5: +providers, cold pool routing fixes ✓
- FIX-S: slot rate limiting ✓
- FIX-N1: price_worker adaptive HTTP poll (5min WS alive / 30s WS down) ✓
- FIX-N2: +Ankr to cold pool ✓
- FIX-N3: execution_worker keepalive removed duplicate web3 eth.block_number ping ✓
- FIX-N4: rpc_monitor removed EXEC_PRECHECK from probed URLs ✓
- FIX-N5: +dRPC, Pocket, OMNIA — expanded to 11 providers ✓

## Expected CU/day after all fixes
- RPC_WARM XKgG7: ~75K/day (was 750K — FIX-N1 10x reduction)
- EXEC_PRIMARY 78A06: ~37K/day (was 147K — FIX-N3)
- EXEC_PRECHECK 2JkTL: ~29K/day (was 77K — FIX-N4)
- Alchemy-cold 5iGly: ~0/day (FIX-N2/N5 free providers absorb cascade)
- TOTAL: ~293K CU/day (was 6M+/day = 94% reduction)

## Pending action
QuickNode upgrade to paid Build tier ($9/mo) for 24/7 reliable fallback without daily limit.
