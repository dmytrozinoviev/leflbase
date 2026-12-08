---
name: project-g1-full-watchlist-live
description: "G1 full сделан 2026-06-13 — движок публикует watchlist_live.db для дашборда (SQLite, не Redis)"
metadata: 
  node_type: memory
  type: project
  originSessionId: f5742952-9767-4901-863d-ca0b464fd0cd
---

G1 full (полный live Экрана 1 дашборда «Заёмщики») реализован 2026-06-13 — движок был «разморожен» ровно для этого одного патча.

**Движок** (`liquidation_engine_v3` → `/opt/radar`): новый `services/watchlist_snapshot_publisher.py` — daemon-тред, раз в 2s дампит `watchlist_cache.snapshot()` + presigned_tx_cache/execution_state в **отдельный SQLite-файл `/opt/radar/db/watchlist_live.db`** (единственный писатель, изолирован от основной БД и hot path, fire-and-forget). Запускается из `main.py` (+6 строк после startup_purge). Несёт поля, которых нет в `positions`: presigned/presigned_fresh, executing/revert_blocked/incl_blocked, tier (эвристика), pre_profit, pre_computed_at.

**Дашборд** (`dashboard` collector): `queries.py` читает `watchlist_live.db` RO (`WATCHLIST_LIVE_DB_PATH`), оверлеит на `/api/borrowers` (`live.mode` = `g1-full` / `g1-lite` если файла нет). Frontend Borrowers.tsx показывает колонки tier/⚡/pre$/статус.

**Почему SQLite-файл, а не Redis** (дизайн §1b закладывал Redis): на live-движке 2 vCPU с историей GIL/CPU-инцидентов новый сервис+зависимость ради снапшота раз в 2s — лишний риск. Отдельный файл = ноль новых сервисов, минимальный blast radius. См. [[reference_ohio_deploy]].

**Деплой движка — хирургический**: `scp` только изменённых файлов в `/opt/radar/`, БЕЗ `rsync --delete` (на боевой торговый движок с реальными деньгами). Перед scp main.py — diff против прода, чтобы не затереть прод-хотфиксы. Все 6 экранов дашборда теперь живые.
