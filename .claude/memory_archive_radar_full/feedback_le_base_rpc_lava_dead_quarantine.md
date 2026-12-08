---
name: feedback-le-base-rpc-lava-dead-quarantine
description: base.lava.build мёртв (410 Gone) и сидел в четырёх пулах + серверном .env — карантин теперь на уровне config._DEAD_RPC_URLS
metadata:
  type: feedback
---

`https://base.lava.build` отдаёт **410 Gone** на любой метод (проверено 2026-08-28). Он был дефолтом `RPC_WARM`, значением `RPC_LAVA`, стоял в `rpc_protocol_pool`/`rpc_cold_pool`/`rpc_logs_pool` и был PRIMARY у `get_attack_w3` — плюс приезжал из серверного `.env`, который код не контролирует.

**Why:** правка одного места не помогала. Ценовой HTTP-поллер держал ровно два URL (`[RPC_WARM, RPC_COLD]`), ротация `(idx+1) % 2` через шаг возвращалась в мёртвую ноду — 3 024 строки `[PRICE] … 410` за 3 часа, bootstrap 5/12 фидов, `price_unseeded` в MORPHO_FLOOR и три ложных TG-алерта `ws_lead stuck` (watchdog брал w3 из того же пула).

**How to apply:** мёртвый эндпоинт добавлять в `config._DEAD_RPC_URLS` — все `RPC_*` читаются через `config._rpc_env()`, который откатывает мёртвое значение из env к проверенному дефолту. НЕ удалять URL молча: датировать причину рядом, ревалидация дешёвая. Ценовой поллер теперь банит 410/402/401/403 перманентно (`workers/price_worker._HTTP_BAN_STATUSES`), 429 — нет, это икота. Проверить пул целиком: `scripts/fixes_2026-08-28/rpc_pool_health.py`. См. [[project-le-base-fixes-2026-08-28]].
