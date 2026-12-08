---
name: reference-hetzner-pylnist
description: "Hetzner исследований arb_engine_base — `ssh pylnist` (~/.ssh/config), ~/research/arb_engine_base, кроны k1_family 01:30 UTC и market_watch; выкладка — rsync нужных файлов"
metadata:
  node_type: memory
  type: reference
  originSessionId: 9b036f45-666d-4408-ae46-73521547f423
  modified: 2026-11-29T19:53:09.936Z
---

- Доступ: `ssh pylnist` (95.217.133.215, ubuntu; `pylnist-root` — root), ключ в `~/.ssh/config`. Не IP боя.
- Дерево: `~/research/arb_engine_base/` (без git), venv `~/research/venv/bin/python`, раннер `~/research/bin/run_probe.sh` (TG по завершении).
- Кроны (EET = UTC+2): `k1_family` 03:30 EET = 01:30 UTC → `ops/cron/k1_family_daily.sh` (research/k1/pmm_map.py + family_report.py); `market_watch_daily.sh` 06:00 EET = 04:00 UTC → бот движка.
- Выкладка: `rsync -azc <файлы> pylnist:research/arb_engine_base/<путь>/` — выборочно (на 29.11 в ops/ только cron/ и market_watch.py; engine/ там старый). Бэкап перед заменой — `~/research/arb_engine_base/backups/`.
- 29.11 владелец: «не позорься, всё записано — ищи» → сначала эта заметка и [[project-arb-engine-sessions]] (строка про rsync).

- 30.11: копия ~/research и /opt/lec → [[reference-hetzner-archive-2026-11-30]]; сервер общий — чужие сервисы не трогать.
