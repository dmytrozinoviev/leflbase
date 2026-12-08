---
name: feedback-db-dir-is-python-package
description: В v3 каталог db/ — Python-пакет (database.py, schema.sql), а не только данные; при переносе исключать только *.db*, иначе No module named 'db'
metadata:
  type: feedback
---

При переезде Ohio на c8g.medium (26.09.2026) исключил из rsync каталог `db/` целиком, считая его
данными, — `import main` упал `ModuleNotFoundError: No module named 'db'`. В `db/` лежат
`database.py`, `schema.sql`, `schema_pg.sql` + сама БД.

**Why:** тот же класс ошибки, что `cache/` на le-base ([[feedback-le-base-deploy-excluded-source-cache]]):
имя каталога похоже на рантайм, а это исходники. Поймано только потому, что перед переключением
был прогон `import main` на новом хосте.
**How to apply:** при любом ручном переносе/бэкапе исключать `db/*.db*` (и `-wal`/`-shm`), не `db/`;
перед переключением трафика — `import main` + pytest (без боевого `.env`) на целевом хосте.
