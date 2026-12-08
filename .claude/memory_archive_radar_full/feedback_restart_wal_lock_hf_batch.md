---
name: feedback-restart-wal-lock-hf-batch
description: При рестарте radar возможна транзиентная WAL-гонка SQLite → падает hf_batch; лечится повторным рестартом
metadata: 
  node_type: memory
  type: feedback
  originSessionId: e6996504-c6a6-4e4e-a740-2b798c5b0781
---

При `sudo systemctl restart radar` иногда первый рестарт ловит **транзиентную WAL-гонку SQLite**: старый процесс ещё не отпустил локи `liquidation_engine_v3.db` к моменту, когда новый процесс делает heavy bootstrap (upsert_borrower при загрузке заёмщиков). Симптом в логах сразу после старта:

```
Exception in thread hf_batch:
  File "/opt/radar/workers/hf_batch_worker.py", line 108, in hf_batch_worker
    db.upsert_borrower(...)
sqlite3.OperationalError: database is locked
```

**Последствие:** поток `hf_batch` (критичный — HF-проекция → admission в watchlist) умирает и worker_supervisor его НЕ переподнимает (за наблюдением 5+ мин не вернулся). Остальной движок при этом работает (sniper/SVR/price/POSITIONS живы) → деградация тихая.

**Как распознать:** после рестарта проверить, что идут `[HF_BATCH] N sent to breakdown` строки. Если 5 мин тишины по HF_BATCH при живом остальном движке — поток умер.

**Лечение:** **повторный чистый рестарт** `sudo systemctl restart radar`. На втором заходе старый процесс уже полностью отпустил локи → bootstrap проходит, hf_batch стартует нормально (видно `[HF_BATCH] N sent to breakdown` + admissions MAINTAIN/OBSERVE-init). Локов 0.

**Это НЕ от кода** — чисто рестарт-тайминг (дубль-процесс на WAL). Воспроизвелось 2026-06-15 при деплое стейбл-залога [[project-stable-collateral-decision]].

**FIX-WAL-LOCK (2026-06-15, локально, НЕ задеплоено):** корень — `db/database.py:get_connection()` открывал соединение **без `busy_timeout`** → коллизия писателей на рестарте кидала `database is locked` немедленно вместо ожидания. Фикс: `connect(timeout=5.0)` + `PRAGMA busy_timeout=5000` → писатель ждёт-ретраит до 5s. Тесты `tests/test_db_busy_timeout.py` (3 passed: pragma=5000, WAL сохранён, 6×40 конкурентных вставок без локов). После деплоя double-restart должен исчезнуть. Также на сервере поднят `SystemMaxUse=2G` в journald (было 6h ретеншна → ~4-5 дней, чтобы аудитить рестарты). Разбор: docs/fixesfromdashboard/2026-06-15_VERIFICATION_PROLIV_FIXES_OFFLINE_REPLAY.md §9.3.

**Правило проверки деплоя:** после каждого рестарта radar — обязательный health-check: `systemctl is-active radar` + grep логов за 60с на `database is locked|Exception in thread hf_batch` + подтвердить `[HF_BATCH] ... sent to breakdown`. См. [[reference_ohio_deploy]].
