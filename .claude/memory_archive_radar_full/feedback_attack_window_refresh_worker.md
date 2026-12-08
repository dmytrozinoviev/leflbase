---
name: attack-window-refresh-worker
description: "attack_window_refresh_loop — dedicated liq_price refresh for HF<1.05 positions via multicall, bypasses positions_queue"
metadata: 
  node_type: memory
  type: project
  originSessionId: e4d59862-75c4-49ac-b120-d82f6b1f244c
---

Новый воркер `workers/attack_window_refresh_worker.py` добавлен 2026-05-25 (pid 1296255+).

**Проблема:** все refreshes шли через positions_queue → breakdown_worker. При 16K+ items в очереди позиции в зоне ликвидации могли 30+ минут иметь stale liq_price → STALE_BLOCK → стрельба по устаревшим данным → not_liquidatable ревертов.

**Решение:** отдельный daemon thread, каждые 20s:
1. `watchlist_cache.snapshot()` — все позиции
2. Фильтр: `oracle_price / liq_price < 1.05` И `liq_price_updated_at > 15s`
3. Batch multicall3 (`aggregate3`) → `getUserAccountData` для всех кандидатов
4. In-place обновление `pos.liq_price` и `pos.liq_price_updated_at`
5. Для corr-пар: обновляет `pos.corr_ratio_liq` (= `liq_price / anchor_price`)

**RPC:** `config.RPC_EXEC_PRECHECK` (Alchemy exec2) — ОБЯЗАТЕЛЬНО full JSON-RPC.
`RPC_EXEC_PRIMARY` (arb1 sequencer) НЕ работает — не поддерживает `eth_chainId`/`eth_call`.

**Throughput:** 53 позиций → ~18s на цикл (Alchemy compute limit). Реальный период ≈ 38s. Для STALE_BLOCK порога 120s это достаточно (3× запас).

**Результат:** 0x006C6daF (wstETH/WETH, HF≈1.005) — ноль STALE_BLOCK событий после деплоя. liq_price_updated_at всегда <40s для позиций HF<1.05.

**How to apply:** При добавлении новых attack-window features — attack_refresh уже покрывает все позиции с HF<1.05. Если нужна меньшая задержка → уменьши `_HF_GATE` или используй ThreadPoolExecutor вместо multicall.
