---
name: feedback-compound-rpc-map-compliance
description: "compound_hf_worker BUG-C32 — неправильный RPC в warm worker; правило: cold pool для фоновых eth_call"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 4a3aae63-6d12-4394-b696-0c38274793e9
---

В BUG-C32 (compound_hf_worker `_check_is_liq_exec`) изначально использовался `config.RPC_WARM`
(publicnode — суточная квота ~6ч) или `config.RPC_EXEC_PRIMARY` (arb1-sequencer — broadcast path).
Оба нарушали RPC Map.

**Why:** Per RPC_MAP.md: Alchemy только HOT path. Publicnode — broadcast path 2 + price HTTP fallback,
имеет суточную квоту (BUG-87 precedent). arb1-sequencer — killer feature для sendRawTransaction.
Warm worker для eth_call (isLiquidatable) должен использовать cold pool.

**How to apply:** Для любых eth_call в warm-path воркерах (compound_hf_worker, etc.) использовать
`get_cold_w3()` + `acquire_cold_slot()` из `services.rpc_cold_pool`. Cold pool: arb1 CDN PRIMARY
(без квоты) + rotation по Ankr/Infura/Nodereal/1rpc/Pocket/publicnode.
isLiquidatable() — on-chain computation, авторитетен с любого RPC (не читает stale storage).

Фикс задеплоен: 2026-05-22, process 662833.
