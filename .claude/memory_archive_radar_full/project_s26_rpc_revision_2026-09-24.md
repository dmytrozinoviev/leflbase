---
name: project-s26-rpc-revision-2026-09-24
description: S26 (24.09) — код ревизии RPC готов и НЕ задеплоен; платные RPC убраны совсем; broadcast остался с одним живым путём; 8 бесплатных ключей мертвы
metadata:
  type: project
---

**S26 «Ревизия RPC», 2026-09-24.** Код в ветке `s3-a3-util-monitor`, коммит `e6f2fd4f`,
**на прод не выкатывался** (шло окно наблюдения S19). Документ:
`liquidation_engine_v4/docs/15_RPC_REVISION.md`, чек-лист деплоя — §9.
Тесты 624 passed / 0 failed (+29). Сессия **не закрыта**: критерий приёмки — строка в
`executions` при первом реверте — проверяется только на живом проде.

**Решение пользователя 24.09: платные RPC не используем вообще**, включая Alchemy.
Реализовано политикой в `config._rpc_env` (`_PAID_RPC_HOSTS`), откат —
`ARB_RPC_ALLOW_PAID=true`. Затронуты четыре роли Alchemy.

🔴 **Следствие, требующее отдельной сессии:** `_BROADCAST_URLS` состоял из
`arb1-sequencer` + Alchemy, и второй мёртв с исчерпания квоты → **боевая рассылка уже
идёт по одному HTTP-пути** плюс Kairos EL. S26 убрала труп, замену не ставила:
кандидат обязан принимать `eth_sendRawTransaction`, а проигравший путь всегда даёт
`nonce too low` (за это Canary F убрал arb1-CDN 03.06).

🔔 **Шаг пользователя:** восемь бесплатных ключей мертвы и лечатся перевыпуском —
Dwellir ×2 и BlockReq (`403 key does not exist/denied`), Ankr и Thirdweb (`401`),
GetBlock (`402 Out of CU`), AllThatNode (`429 daily`), Nodereal (`429 monthly`).

🆕 Найден один новый бесплатный эндпоинт без ключа: `arb-pokt.nodies.app` (39 мс,
8/8 под серией, getLogs ✓) → `ARB_RPC_POKT_NODIES`.

Флаги: `ARB_RECEIPT_ROTATION` и `ARB_REPLAY_RPC_STRICT` включены по умолчанию
(прецедент S3), `ARB_PROTOCOL_POOL_G7` и `ARB_COLD_POOL_QUOTA_CD` — выключены, их
включение это шаг деплоя. Связано: [[project-v3-receipt-blind-alchemy-2026-09-24]],
[[feedback-fallback-must-precede-the-verdict]], [[feedback-probe-the-path-not-the-chain-id]].
