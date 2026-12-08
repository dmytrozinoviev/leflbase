---
name: reference-dashboard-schema-migration-order
description: Dashboard schema.sql footgun — CREATE INDEX on a migrate-added column crashes existing server DBs
metadata: 
  node_type: memory
  type: reference
  originSessionId: ee160309-4fc2-411d-92cc-3686beea4fde
---

В `dashboard/collector/db/store.py:connect()` порядок: `executescript(schema.sql)`
СНАЧАЛА, потом `_migrate()` (идемпотентные `ALTER ADD COLUMN`). Поэтому **любой
`CREATE INDEX`/constraint по колонке, которую добавляет `_migrate`, нельзя класть в
`schema.sql`** — на свежей БД сработает, но на УЖЕ существующей серверной
`dashboard.db` `CREATE TABLE IF NOT EXISTS` не добавляет колонку, а `CREATE INDEX`
по ней в `executescript` падает `sqlite3.OperationalError: no such column: <col>`
→ краш-луп коллектора (systemd Restart=always маскирует как `active`).

Такие индексы создавать ТОЛЬКО в `_migrate` ПОСЛЕ `ALTER ADD COLUMN`. Примеры:
`idx_ml_atlas` (is_atlas), `idx_ml_protocol`/`idx_oe_protocol` (protocol).

**How to apply:** добавляешь колонку через `_migrate._add_columns` → её индекс тоже
в `_migrate` (`conn.execute("CREATE INDEX IF NOT EXISTS …")`), не в `schema.sql`.
Тест на свежей БД НЕ ловит баг — воспроизводить на копии с уже существующей
таблицей без новой колонки (`ALTER TABLE … DROP COLUMN` + reconnect).

Поймано в проде 2026-06-19 при деплое мультипротокольности (Слой 0 положил
`CREATE INDEX … (protocol,…)` в schema.sql). См. [[project-v3-adapter-layer]] и
`dashboard/docs/multiprotocols/PLAN_MULTIPROTOCOL_DASHBOARD.md` §7.
Деплой дашборда: `dashboard/deploy/deploy.sh` → `/opt/radar-dashboard/`,
`systemctl restart radar-dashboard`, API на `127.0.0.1:8080` (SSH-туннель).
