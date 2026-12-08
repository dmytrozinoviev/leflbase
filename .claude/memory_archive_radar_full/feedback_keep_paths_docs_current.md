---
name: feedback-keep-paths-docs-current
description: "🔴 .claude/MORPHO_PATHS.md и .claude/MOONWELL_PATHS.md держать актуальными — обновлять в той же сессии при любой выкладке/смене .env/статуса путей le-base (шапка «Обновлён», код на проде, статусы)"
metadata:
  node_type: memory
  type: feedback
  originSessionId: b492376e-ab34-4d1a-abf2-7576941a06b4
  modified: 2026-11-01T15:25:03.399Z
---

`.claude/MORPHO_PATHS.md` (и парный `.claude/MOONWELL_PATHS.md`) — сводки путей le-base, которые владелец читает как текущее состояние. Держать их актуальными: при каждой выкладке кода, смене `.env`, изменении статуса пути или плана (Denim и т.п.) — обновить в той же сессии и закоммитить вместе с записью в `.claude/VIRGINIA.md`.

Что править: шапку «**Обновлён:**» (дата + что), строку «код на проде = <коммит>», статусы путей и § Denim, раздел «Что дальше» (снимать сделанное). Отчёты сессий (`w1_denim/reports/s0*`) — история, их не переписывать.

**Why:** владелец 01.11 попросил держать MORPHO_PATHS актуальным: после выкладки DS он стоял на «Статус 31.10 / С4c 🟡», «код на проде = 7968e775», а MOONWELL_PATHS ещё писал «пути слепнут» при готовом переходе — легко пропустить, потому что VIRGINIA.md обновлялся, а сводки путей нет.
**How to apply:** после деплоя le-base чек: VIRGINIA → MORPHO_PATHS → MOONWELL_PATHS (→ MW_PATHS_STATUS в docs при изменениях Moonwell). Связано: [[project-morpho-paths-mp-2026-10-27]], [[project-base-denim-2026-11-05]].
