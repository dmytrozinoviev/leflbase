---
name: feedback-compound-zombie-loop-c31
description: "BUG-C31 Compound zombie loop без TG-спама — cold pool стейл балансы re-adding Oracle-gate-rejected позиций в watchlist каждые 120s. Fix: scan_gate_reject(600s)."
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 1c8e9372-1348-4293-90f2-dd454108a156
---

## BUG-C31: Compound scan_gate_reject (2026-05-22)

После BUG-C28/C29/C30 TG-спам остановлен, но zombie loop продолжался без TG:
- `compound_hf_worker` TRIGGER каждые ~120s для одних и тех же заёмщиков
- `compound_execution_worker` oracle gate rejection (isLiquidatable=False)
- `scan_positions` re-добавляет их через 60s (cold pool показывает заниженные балансы)

**Root cause:** cold pool (`arb1.arbitrum.io`) возвращает stale understated collateral balances.
Например: 1.49 WETH показывает (наш HF=0.487), реально 3.06+ WETH (Alchemy isLiq=False).
`BUG-C30` ловит только `raw>0 but price=0`, НЕ ловит `raw=0 but actual_balance>0`.

**Why:** 6 TG-пушей в process 533179 (21:14–22:10 UTC) были РЕАЛЬНЫМИ — цены в момент деплоя были ниже, isLiquidatable()=True. Цены восстановились, теперь False. НЕ зомби.

**Fix (BUG-C31):** добавлен `scan_gate_reject(600s)` в `cache/compound_watchlist.py`.
- После oracle gate rejection: `oracle_gate_reject(120s)` (для hf_worker) + `scan_gate_reject(600s)` (для scan_positions)
- `scan_positions` проверяет `is_scan_gate_rejected(addr)` перед `_cw.upsert()`
- Цикл замедляется с 120s до 600s (5x менее wasteful)

**How to apply:** При любом Compound oracle gate zombie loop — проверить что scan_gate_reject выставляется на rejection path И что scan_positions проверяет его. [[feedback-compound-zombie-fire-loop]]
