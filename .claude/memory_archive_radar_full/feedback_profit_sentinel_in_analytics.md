---
name: feedback-profit-sentinel-in-analytics
description: "-999_999 у simulate_profit — управляющий флаг, а не деньги; в аналитические колонки писать нельзя"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 9811631c-54b4-4b8a-8c51-76fc61cd7d52
  modified: 2026-07-26T20:23:19.160Z
---

`analysis/profit_simulator.simulate_profit()` возвращает `expected_profit_usd = -999_999.0` как **управляющий флаг «исполнить нельзя»**: swap OOG (`:228`, LUSD с долгом > `SWAP_OOG_LUSD_MAX_DEBT_USD`=$500) и `pool_too_shallow` (`:447`). В гейтах он load-bearing — Gate 5 блокирует такую позицию (см. BUG-GATE5-GATE6-ORDER), менять источник нельзя.

Баг был на границе с аналитикой: `liquidation_call_monitor._compute_profit_estimate` писал сентинел в `missed_liquidations.estimated_profit_usd` как сумму в долларах → 142 строки × −$999 999 = SUM **−$142M** за историю (−$23M за 30 дней), плюс ярлык `profit_too_low` вместо настоящей причины. Реальная картина после чистки: 30 дней = **$2 192** упущенного (не-Atlas), всё время = $39 315.

**Why:** любой SUM/AVG по колонке с сентинелом даёт мусор, а неверный `filter_reason` уводит разбор промахов не туда. Другие таблицы (`liq_gate_skips`, `decision_misses`, `execution_attempts`, `opportunities`) чисты — проверено 2026-07-26.

**How to apply:** ✅ починено 2026-07-26 (коммит 5a834e21, задеплоено): сентинел/`pool_too_shallow` → `estimated_profit_usd = NULL` + `filter_reason` = `swap_oog_skip` | `pool_too_shallow`, `would_be_filtered=1` сохранён. История (142 строки) вычищена тем же правилом. Общее правило: сентинелы гейтов НЕ пересекают границу «движок → аналитическая колонка» — там либо NULL, либо честное число. Связано: [[project-arb-revert-dual-liq-price-2026-07-26]], [[feedback-gs-ctx-leak-gate-skips]].
