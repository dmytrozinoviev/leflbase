---
name: feedback-compound-bugc33-scan-verify
description: BUG-C33 — isLiquidatable() verify в scan_positions до добавления в watchlist; batch size 50; evict TTL 60s
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 4a3aae63-6d12-4394-b696-0c38274793e9
---

**BUG-C33:** В `scan_positions` после `_batch_compute_hf()` нужна batch-верификация
is_liq=True кандидатов через `_batch_is_liquidatable()` ПЕРЕД добавлением в watchlist.

**Why:** `_batch_compute_hf` читает `collateralBalanceOf` через cold pool (может быть stale) →
false HF < 1.0. `isLiquidatable()` — on-chain Chainlink computation → авторитетен независимо
от RPC. Fail-open: если verify упал → treat all candidates as verified (не блокируем реальные лик.).

**Root cause Compound zombie loops:** холодный пул возвращает заниженные balances →
hf < 1.0 false positive → watchlist → hf_worker → execution_worker (isLiquidatable=False) →
remove + reject → через 600s scan re-adds → цикл. BUG-C33 ломает цикл на ранней стадии.

**_COMPOUND_HF_ADDR_PER_BATCH 10 → 50:**
- 5x больше адресов на aggregate3 call
- Scan 44min → ~13min (3.4× speedup, payload latency не линейна)
- 50 addr × 7 calls = 350 sub-calls OK на arb1/Ankr/Infura/1rpc; Nodereal batch broken → ротация
- Не трогать COMPOUND_BATCH_SIZE=50 (для isLiquidatable batches — уже был оптимален)

**_EVICT_STALE_SEC 120s → 60s:** stale watchlist entries очищаются быстрее.

Задеплоено: 2026-05-22, process 662833.
Файлы: workers/compound_hf_worker.py, protocols/compound_adapter.py
