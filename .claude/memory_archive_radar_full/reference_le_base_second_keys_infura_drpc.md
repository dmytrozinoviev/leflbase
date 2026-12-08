---
name: reference-le-base-second-keys-infura-drpc
description: "le-base Infura 3 ключа (RPC_INFURA/_2/_3, IK3 02.11) + dRPC 2 ключа; Infura #1 выжег СУТОЧНУЮ квоту к 07:30 UTC 02.11 — не только лимит в секунду; потолок 25k/сут на ключ"
metadata:
  type: reference
---

le-base: `RPC_INFURA`, `RPC_INFURA_2` (IK2 30.10), `RPC_INFURA_3` (IK3 02.11, новый ключ владельца) — отдельные слоты подряд в logs/cold/protocol/broadcast/oracle_logs; `RPC_DRPC_KEY(_2)` так же.
🔺 IK2 30.10 считал 429 Infura «лимитом в секунду» — 02.11 Infura #1 отдавал 429 даже на одиночный eth_blockNumber = выжженная суточная квота (сброс 00:00 UTC), добита лавиной после смерти Chainstack. Второй слот = вдвое больший расход, а не запас.
Потолок `RPC_BUDGET_DAILY` inf#1..3 = 25 000 вызовов/сут (Infura считает кредиты по методу — калибровать по отчётам) → [[project-rpc-budget-2026-11-02]].
Tenderly: только публичный шлюз без ключа.
