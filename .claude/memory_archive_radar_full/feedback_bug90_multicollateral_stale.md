---
name: feedback-bug90-multicollateral-stale
description: BUG-90 — _inactive_seen skip не чистил _refresh_times; mark_borrower_inactive некорректен для активных должников с изменёнными парами
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 830cd279-f085-4712-baa2-44879259b397
---

## BUG-90 (2026-05-19): WATCHDOG CRITICAL + STALE_BLOCK для multi-collateral заёмщиков

**Rule:** Когда `fetch_user_positions` возвращает `[]` для заёмщика с реальным Aave долгом — это не "repaid", а "поменял пару". Нужно два разных пути обработки.

**Why:** Заёмщики типа `0x730619A7` (WBTC/USDC, $55K долга в других активах) создавали вечный цикл: hf_batch добавлял PENDING → `add_position` вызывал `_touch` → `_refresh_times` обновлялся → breakdown находил `_inactive_seen` → МОЛЧАЛИВЫЙ SKIP без `_remove_from_health` → `_refresh_times` старел → WATCHDOG CRITICAL. Повтор каждые ~900s.

**How to apply:** В `position_breakdown_worker.py`:

1. В `_inactive_seen` skip path ОБЯЗАТЕЛЬНО вызывать `_remove_from_health(borrower)`:
```python
if borrower in _inactive_seen:
    _remove_from_health(borrower)  # prevent WATCHDOG stale noise on re-queued inactive
    continue
```

2. В `not positions` path — `mark_borrower_inactive` только если debt < $100 (реально погасили):
```python
_br_row = db.get_borrower(borrower)
_has_active_debt = bool(_br_row and float(_br_row.get("total_debt_usd") or 0) > 100)
if not _has_active_debt:
    db.mark_borrower_inactive(borrower)
```

**Диагностика:** `fetch_user_positions(borrower) == []` при HF=1.070 и debt=$55K — заёмщик сменил пару, не погасил долг.

**Документ:** `docs/Фиксы последовательно/После исполнений/2026-05-19_BUG90_STALE_LIQ_PRICE_FALSE_POSITIVE_MULTICOLLATERAL.md`
