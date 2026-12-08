---
name: feedback-no-heavy-research-on-prod-ip
description: Heavy research RPC (estimateGas/receipts/getLogs loops) must not run from arb-c-large — it burns the free-node quotas the ledger depends on
metadata:
  type: feedback
---
Тяжёлые исследовательские прогоны (тысячи eth_estimateGas / eth_getBlockReceipts / eth_getLogs через ops.funds.rpc) НЕ запускать
с боевого arb-c-large — только с Hetzner (pylnist) или Mac.

**Why:** 01.12.2026 мои разборы соперников R-plain с боевого IP выжгли суточную квоту 1rpc.io и дали 429 у baseazul — это узлы
учёта (ledger, 16 бесплатных, ×0.7 темпа); учёт стал делать ≈ 2.6 бл/с при 5 бл/с цепи, тревоги «учёт отстаёт на 731 блоков».
**How to apply:** на боевом сервере — только лёгкие разовые запросы (десятки), разборы с сотнями запросов — с другого IP;
данные движка (jsonl) копировать на Hetzner/Mac. Связано: [[project-layer-rplain-2026-11-30]].
