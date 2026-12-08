---
name: project-migration-c-large-2026-11-29
description: "arb_engine_base переехал 29.11 18:41 UTC на Lightsail arb-c-large (c5.large, без кредитов); старый le-base-44 остановлен, не удалён; IP 100.60.101.139 тот же"
metadata:
  node_type: memory
  type: project
  originSessionId: f03580cb-7ec8-400e-ade2-4836bfe45e4c
  modified: 2026-11-30T07:02:24.576Z
---

29.11.2026 18:39:29 → 18:41:10 UTC (простой ≈ 1 мин 45 с) arb_engine_base переехал на Lightsail **`arb-c-large`** (`c_large_1_0` = c5.large, Xeon 8275CL 3.0 ГГц, 4 ГБ, без burst-кредитов, $42/мес). Статический IP `le-base-ip` = **100.60.101.139** перевешен — ssh/выкладка (`ops/deploy_le_base44.sh`) без изменений; ключ тот же.
Старый **`le-base-44`** (52.91.199.48) — сервисы остановлены и выключены из автозапуска, crontab пуст, НИЧЕГО не удалено (полная история orders только там и в снимке `le-base-44-pre-clarge-20261129`); **30.11 07:38 UTC удалён вместе со снимком (слово владельца); в Lightsail во всех регионах только `arb-c-large` + `le-base-ip`, EC2 пуст.** **30.11 07:01 UTC: le-base полностью заархивирован локально → `Radar/liquidation_engine_base/server_archive_le-base-44_2026-11-30/ (gitignored)`** (БД целиком, .env*, /opt/le-base без venv, юниты/кроны; проверено тест-восстановлением); arb: сжатая копия при переезде ПОТЕРЯЛА заявки orders под fills/missed (на новом 115/3933 fills с заявкой) — 30.11 вынуты 11 667 шт. → `arb_engine_base/data/archive/orders_ref_le-base-44_20261129.db` (+ Hetzner ~/research/arb_engine_base/data/archive/); исследования с JOIN orders до 29.11 — ATTACH этого файла; остальные 12.5 млн orders не нужны (retention keep_days 3). le-base выключен (на новом postgresql/le-base disabled).
На новом: пауза по кредитам выкл (`guard.credits_file ""`), сторож кредитов и отчёт le-base в crontab закомментированы; aeb.db — компактная (orders за 6 ч + малые таблицы, `ops/db_compact_copy`).
**Why:** ×1.6 скорость (модель p90 17 → 5.8 мс), без кредитов, дешевле на $2. **How to apply:** имя инстанса в документах/скриптах «le-base-44» теперь = старый; боевой — arb-c-large. Урок: большую SQLite на Lightsail не копировать rsync-ом по блокам — базовые IOPS (≈ 480) душат боевой движок.
Связано: [[reference-server-options-2026-11-29]], [[project-day-review-2026-11-29]].
