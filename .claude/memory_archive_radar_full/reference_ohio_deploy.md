---
name: Ohio server — SSH, deploy, monitoring
description: Ohio — SSH, деплой, мониторинг. ПРАВИЛО: БД авторитетна только на сервере, НИКОГДА не заливаем (все 3 .db* в exclude)
type: reference
originSessionId: 60d8f0cf-6c11-46b1-aec4-27bb1ead83b0
modified: 2026-08-19T06:36:50.080Z
---
## SSH

```bash
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71
```

Ключ: `/Users/tehnoezh/Documents/Radar/le-key.pem`
IP: `3.21.95.71`
User: `ubuntu`

> 🔴 **Ключ переехал (обнаружено 2026-08-19):** старый путь `liquidation_engine_v2/le-key.pem` больше не существует — файл теперь лежит в корне `Radar/le-key.pem`. Если где-то в коде/скриптах/доках всплывёт старый путь — это стало неверным, поправить на новый.

---

## 🔴 ПРИНЦИП: БД НИКОГДА не заливаем на сервер

**Актуальная база данных существует ТОЛЬКО на сервере (`/opt/radar/db/liquidation_engine_v2.db`).**
Локальные `*.db`/`*.db-wal`/`*.db-shm` — это устаревшие копии/бэкапы, НЕ источник истины. Деплой
кода НИКОГДА не должен перезаписывать серверную БД. Поэтому в каждом rsync обязателен полный
набор `--exclude` для всех трёх `.db*` (см. ниже). Если нужны серверные данные локально — только
СКАЧИВАТЬ (scp dump, раздел «Бэкап»), никогда не заливать обратно. Заливка БД = уничтожение прода
(инцидент 2026-05-29, 184k заёмщиков). Это правило, а не рекомендация.

## Деплой кода — только скриптом

🎯 **С 23.09.2026 (сессия S1) строка `rsync` руками не набирается.** Единственный способ:

```bash
cd /Users/tehnoezh/Documents/Radar/liquidation_engine_v3
./deploy.sh                          # сухой прогон — ПО УМОЛЧАНИЮ, читать строки глазами
./deploy.sh --go                     # боевой, без рестарта
./deploy.sh --go --restart --tag S3  # боевой + рестарт + git-тег prod-YYYY-MM-DD-S3
./healthcheck.sh                     # .DEPLOYED_FROM, NRestarts, tracebacks, kill switch, сверка с HEAD
```

Скрипт (`liquidation_engine_v3/deploy.sh`): источник прибит внутри файла, отказывается
работать на грязном дереве, печатает уезжающий коммит, после успеха пишет
`/opt/radar/.DEPLOYED_FROM`. Exclude-лист и обоснование каждой строки — внутри скрипта.
Откат: `git checkout <тег> && ./deploy.sh --go` (вторая линия; первая — флаг в `config.py`
с дефолтом «как было»).

**🔴 `--delete` НЕ используется** (подтверждено 23.09.2026 осмотром сервера). Под
`/opt/radar/` живут каталоги, которых нет в дереве v3: `cross_pool_arb/` (со своей живой
`arb_engine.db`), `chains/`, `engine/`, `protocols/`. Деплой кода ничего удалять не должен.
🔔 `.claude/OHIO.md` до 23.09 рекомендовал `--delete` прямым текстом — противоречило этому
файлу. Исправлено; теперь обе инструкции ведут в `deploy.sh`.

**🔴 `cache/` в exclude не попадает** — это исходный пакет, а не рантайм (грабля le-base).

**🔴 `*.db-wal` и `*.db-shm` в exclude обязательны.** Маска `*.db` НЕ покрывает sidecar
SQLite. Без них локальный WAL улетает на сервер, при рестарте SQLite накатывает чужой WAL
на серверный `.db` → `database disk image is malformed`. Так уничтожена прод-БД 2026-05-29
(184k заёмщиков). В скрипте все три маски есть.

**ВАЖНО: `--exclude='.env'`** — .env никогда не деплоится rsync'ом (изолирован).

Если изменили `.env` — деплоить отдельно через scp:
```bash
scp -i /Users/tehnoezh/Documents/Radar/le-key.pem \
  /Users/tehnoezh/Documents/Radar/liquidation_engine_v3/.env \
  ubuntu@3.21.95.71:/opt/radar/.env
```

Потом рестарт:
```bash
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sudo systemctl restart radar"
```

---

## Управление сервисом

```bash
# Рестарт
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 "sudo systemctl restart radar"

# Статус
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 "sudo systemctl status radar --no-pager"

# Остановить
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 "sudo systemctl stop radar"
```

---

## Логи

```bash
# Стрим логов в реальном времени
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sudo journalctl -u radar -f"

# Только FIRE/REVERT/SEND
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sudo journalctl -u radar -f" | grep -E "FIRE|REVERT|send="

# Последние N строк
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sudo journalctl -u radar --no-pager -n 100"
```

---

## Продакшн путь на сервере

- Код: `/opt/radar/`
- .env: `/opt/radar/.env`
- **DB (v3, АКТИВНАЯ):** `/opt/radar/db/liquidation_engine_v3.db`
- ~~DB (v2, архив):~~ `/opt/radar/db/liquidation_engine_v2.db` — НЕ актуальна
- Venv: `/opt/radar/venv/`

---

## 🔴 ПРАВИЛО ДЛЯ АНАЛИТИЧЕСКИХ СКРИПТОВ

**Аналитические скрипты, читающие нашу DB (liq_gate_skips, decision_misses, executions, missed_liquidations) должны быть запущены НА СЕРВЕРЕ, или предварительно скачать БД через scp.**

Локальный файл `liquidation_engine_v3/db/liquidation_engine_v3.db` — УСТАРЕВШАЯ КОПИЯ, данных за последние часы/дни там нет.

**Вариант A — запустить на сервере (рекомендуется):**
```bash
# Деплоим скрипт на сервер
scp -i /Users/tehnoezh/Documents/Radar/le-key.pem \
  liquidation_engine_v3/analytics/full_report_v3.py \
  ubuntu@3.21.95.71:/opt/radar/analytics/

# Запускаем там же
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "cd /opt/radar && venv/bin/python analytics/full_report_v3.py --hours 24"
```

**Вариант B — скачать БД локально перед запуском:**
```bash
# Безопасный dump с сервера (без прерывания WAL)
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sqlite3 /opt/radar/db/liquidation_engine_v3.db '.backup /tmp/radar_v3_snapshot.db'"

scp -i /Users/tehnoezh/Documents/Radar/le-key.pem \
  ubuntu@3.21.95.71:/tmp/radar_v3_snapshot.db \
  /tmp/radar_v3_snapshot.db

# Потом запускать с --db /tmp/radar_v3_snapshot.db
python liquidation_engine_v3/analytics/full_report_v3.py --hours 24 --db /tmp/radar_v3_snapshot.db
```

---

## Бэкап базы данных (v3)

```bash
# Dump на сервере
ssh -i /Users/tehnoezh/Documents/Radar/le-key.pem ubuntu@3.21.95.71 \
  "sqlite3 /opt/radar/db/liquidation_engine_v3.db .dump | gzip > /tmp/db_dump_v3.sql.gz"

# Скачать локально
scp -i /Users/tehnoezh/Documents/Radar/le-key.pem \
  ubuntu@3.21.95.71:/tmp/db_dump_v3.sql.gz /tmp/db_dump_v3.sql.gz
```


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
**Активный (v3, LIVE, код W3a с 05.10 10:22 (S2+S5-prep, флаги off); до него f0b2b9d9 с 04.10 07:13 — окно W2d (N2b, флаг off); до него 487e4b40 окно 2b (код N2/N3/N1-2/N5/N5b/N8, все флаги off, .env не менялся), тег prod-2026-10-03-W2b; до него окно 2a 03d55f3d; J5 enforce ВКЛ с L1; TG фрагильности ВЫКЛ; .env окно 3a 02.10 19:50 — L10/LOG_QUIET/WSL v2 on, фид pin 104):** `liquidation_engine_v3/` → `/opt/radar/`, деплой **только** через `liquidation_engine_v3/deploy.sh` (сухой прогон по умолчанию, `--go` боевой, `--tag` = откат; состояние прода — `./healthcheck.sh`). **Форка v4 нет** — `v4` это имя программы работ (`liquidation_engine_v4/docs/`, только документы). v2 удалён коммитом `90c4fe39`.
