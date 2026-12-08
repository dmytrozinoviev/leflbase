---
name: feedback-le-base-rpc-warm-lava-dead
description: "RPC_WARM=base.lava.build на le-base мёртв (410 Gone), а price_worker ротирует обратно в него — источник ws_lead-алертов и price_unseeded-блокировок"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: fbfd3f52-2367-488e-a502-425efde80a63
  modified: 2026-08-28T18:48:23.108Z
---

`https://base.lava.build` отдаёт **410 Gone** (сервис закрыт). На Virginia он всё ещё стоит как
`RPC_WARM` в `/opt/le-base/.env` и как дефолт в `config.py:28`.

**Why:** `workers/price_worker.py:931` строит список ровно из двух URL —
`_http_urls = [RPC_WARM, RPC_COLD]`, а на 3 фейлах делает `(_http_idx+1) % len(...)`, то есть через
шаг **возвращается в мёртвую ноду**. В логах буквально
`[PRICE] tBTC poll error: 410 … → [PRICE] HTTP 3× fail — switching to https://base.lava.build`.
За 3 часа 3 024 строки `[PRICE] … poll error`. Следствия: возраст выборки цены вылезает за
`MORPHO_PRICE_MAX_AGE_SEC=900` → safety floor рубит фаер (`price_unseeded:<sym>`); тот же lava в
`rpc_logs_pool` роняет re-confirm в `_ws_lead_watchdog` → Telegram-алерты
`🩺 ws_lead stuck: tBTC` каждые 30 мин.

**How to apply:** увидел `ws_lead stuck` или `price_unseeded` на le-base — сначала проверь, жив ли
эндпоинт (`curl -o /dev/null -w '%{http_code}'`), а не логику гейтов. Текст алерта врёт: «gate 16
блокировал fires» относится к Aave-пути, а на Virginia `SUPPORTED_PROTOCOLS=["morpho"]` и gate 16
не исполняется вообще. Чинить: выкинуть lava, дать price_worker полноценный ротируемый список
(как `rpc_protocol_pool.get_spot_w3`) и перманентный бан на 410/402.
Контекст → [[project-le-base-proliv-2026-08-28-cbada]].
