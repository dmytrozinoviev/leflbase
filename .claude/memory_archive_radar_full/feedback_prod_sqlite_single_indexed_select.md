---
name: feedback-prod-sqlite-single-indexed-select
description: Сверка списка адресов с прод-БД — одна выборка по индексу и сравнение локально; WHERE lower(address)=? в цикле = полный скан на каждый адрес
metadata:
  node_type: memory
  type: feedback
  originSessionId: 2a87d516-91be-407e-a688-7c6e00a928ff
  modified: 2026-10-01T07:47:52.153Z
---

01.10 сверка 29k адресов переписи с `borrowers` шла циклом `WHERE lower(address)=lower(?)` — функция на колонке выключает индекс, каждый
адрес = полный скан 187k строк; процесс занял единственное ядро Ohio на 3 мин (06:29–06:32 UTC), убит. Движок не пострадал (loop-lag p95 2 мс),
но мог. Правильно: `SELECT lower(address)||'|'||… FROM borrowers WHERE is_active=0` одним запросом (5.5 с) → файл → сравнение у себя.

**Why:** c8g.medium — одно ядро на движок и всё остальное; `-readonly` защищает данные, но не CPU.
**How to apply:** на проде — только запросы по индексу или одна выгрузка; никаких циклов запросов и функций на индексных колонках; длинное —
локально по выгрузке. Связано: [[feedback-sqlite-online-backup-live-db]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🔴 [Прод-SQLite: одна выборка по индексу и сравнение локально; lower(address) в цикле занял ядро Ohio на 3 мин](feedback_prod_sqlite_single_indexed_select.md)
