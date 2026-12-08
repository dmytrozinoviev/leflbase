---
name: feedback-smoke-run-no-tg
description: Дымовой запуск arb_engine_base с Mac (--no-orders) шлёт «старт ядра» в боевой TG-бот — запускать с TG_TOKEN= TG_CHAT=
metadata:
  node_type: memory
  type: feedback
  originSessionId: 88c09064-45e8-4a83-bd17-0073d02c2918
  modified: 2026-11-29T16:50:20.976Z
---

Локальный `venv/bin/python -m engine.main --no-orders` берёт TG_TOKEN/TG_CHAT из `arb_engine_base/.env` и пишет в бот движка «⚙️ старт ядра @N без ордеров» — 29.11 (16:11, 16:48) владелец принял это за событие на сервере.

**Why:** владелец читает бот как ленту боевого движка; лишнее сообщение = ложная тревога и прерванная работа.
**How to apply:** дымовые/локальные прогоны — `TG_TOKEN= TG_CHAT= venv/bin/python -m engine.main --no-orders …` (`read_env` берёт TG_* из окружения поверх .env). Если сообщение всё же ушло — сразу сказать владельцу, что это локальный прогон.
