---
name: reference-le-base-archive-2026-11-30
description: "Где лежит полный архив le-base (БД, .env, дерево) со старого le-base-44 и как поднять le-base снова"
metadata:
  node_type: memory
  type: reference
  originSessionId: f03580cb-7ec8-400e-ade2-4836bfe45e4c
  modified: 2026-11-30T07:35:21.545Z
---

**le-base ⛔ ВЫКЛ с 29.11.2026 15:28 UTC** (решение владельца: CPU отдан под arb). 30.11 старый Lightsail `le-base-44` (52.91.199.48) полностью заархивирован, затем 07:38 UTC инстанс и снимок `le-base-44-pre-clarge-20261129` УДАЛЕНЫ — архив ниже единственный источник (кроме `/opt/le-base` на arb-c-large из снимка 29.11).

**Архив:** `/Users/tehnoezh/Documents/Radar/liquidation_engine_base/server_archive_le-base-44_2026-11-30/` (gitignored правилом `server_archive_*/` в `liquidation_engine_base/.gitignore`; ⚠ секреты — приватные ключи KEY_*, TG, RPC; в git/облако без шифрования не класть). Внутри `README.txt` + `SHA256SUMS` (`shasum -a 256 -c SHA256SUMS`).
- `db_liquidation_engine_base.dump` — pg_dump -Fc всей БД (Postgres 16.15), 26 таблиц, вкл. `liq_gate_skips` 2.49 млн; проверено тест-восстановлением: счётчики = серверу
- `db_globals.sql` — роли (`radar_base`)
- `opt_le-base.tgz` — `/opt/le-base` без venv/__pycache__ (4592 файла): **актуальный `.env` (22.11)** + все `.env.bak*`/`.env.live`/`.env.dryrun`, `backups/`, `data/` (вкл. `svr_oracle_feeds.json.gz`), `logs/` (вкл. `fires/`), `archive-virginia/` (финальный дамп и .env Virginia 27.09)
- `etc_postgresql.tgz` — `/etc/postgresql/16` (postgresql.conf, pg_hba), journald.conf, ufw rules
- `home_etc_misc.tgz` — юниты `le-base.service`/`atlas-solver.service`, tmpfiles.d, `~/crontab.bak.*` (крон `owner_profit_sweep` — в `crontab.bak.20261129_le_off`), `~/probes*`, `~/mw_smoke_*`, `~/code_bak_*.tgz`
- ⚠ локальный `liquidation_engine_base/.env` — СТАРЫЙ (27.09); боевой — только в `opt_le-base.tgz`. На сервере git не было — дерево в архиве может отличаться от локального, сверять по содержимому.

**Поднять снова:**
1. Сервер: на `arb-c-large` (100.60.101.139) уже есть `/opt/le-base` из снимка 29.11, postgresql и le-base там disabled — но CPU занят arb (решать про ресурс с владельцем, [[feedback-dont-cut-scope-without-asking]]). Иначе — новый инстанс, Ubuntu 24.04 + Postgres 16 + Python 3.12, `scripts/provision_host.sh`.
2. БД: `psql -f db_globals.sql` → `createdb -O radar_base liquidation_engine_base` → `pg_restore --no-owner -d liquidation_engine_base db_liquidation_engine_base.dump` (или чистая схема `db/schema.sql`).
3. Код + `.env` из `opt_le-base.tgz`, venv по `requirements.lock.txt`, coincurve ([[feedback-python-signing-backend-coincurve]]).
4. Перед включением: балансы KEY_* (KEY_2 0.056 ETH 29.11 ушёл в казну arb), дымовой старт с `TG_TOKEN= TG_CHAT=` ([[feedback-smoke-run-no-tg]]), `sudo systemctl enable --now le-base`, раскомментировать крон `# LE-OFF 29.11`.
5. Документы: `.claude/VIRGINIA.md`, `.claude/RPC_MAP.md`, MORPHO_PATHS/MOONWELL_PATHS.

Заодно со старого вынуты заявки arb под fills/missed (их потеряла сжатая копия при переезде) → `arb_engine_base/data/archive/orders_ref_le-base-44_20261129.db` (+ Hetzner) — см. [[project-migration-c-large-2026-11-29]].
