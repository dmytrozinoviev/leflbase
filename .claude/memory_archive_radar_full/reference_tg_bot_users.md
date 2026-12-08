---
name: reference-tg-bot-users
description: Кто имеет доступ к TG-боту арб-движка и где два списка получателей (бой и Hetzner) — они не синхронизируются
metadata:
  node_type: memory
  type: reference
  originSessionId: a561b322-d1dc-432b-bf09-29e2a127f97d
  modified: 2026-12-08T06:48:38.507Z
---

С 07.12.2026 у бота движка два пользователя: владелец (TG_CHAT) и @Any1783 (id 1513184215) — решение владельца: полный доступ и все пуши.

Списки получателей живут в ДВУХ местах и сами не сверяются:
- бой (arb-g-large): `/opt/arb-engine/data/engine/tg_users.json` — привязка по приглашению `TG_INVITE_USERNAMES` в `.env` (engine/tgusers.py), бот перечитывает файл без рестарта;
- Hetzner (`ssh pylnist`): `~/research/.tg_engine`, строка `CHAT=id1,id2` (первый — владелец) — отчёты market_watch и pp_scout_report, вписывается руками.

**How to apply:** добавляя или убирая пользователя бота, править оба места. Ошибки исследовательских кронов владельцу идут через исследовательский бот (`~/research/.tg`), остальным — через бот движка.
