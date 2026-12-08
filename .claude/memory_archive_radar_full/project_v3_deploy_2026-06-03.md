---
name: project-v3-deploy-2026-06-03
description: "v3 задеплоен на сервер 2026-06-03, заменил v2. Директории, DB, инстанс — всё изменилось."
metadata: 
  node_type: memory
  type: project
  originSessionId: 548f5b86-707e-460b-a70c-bd8d87fc196b
---

# v3 деплой — 2026-06-03

**Активный движок переключён с v2 на v3.**

## Директории — КРИТИЧНО не перепутать

| Что | Локально | На сервере |
|-----|----------|------------|
| **Активный код (v3)** | `/Users/tehnoezh/Documents/Radar/liquidation_engine_v3/` | `/opt/radar/` |
| v2 (остановлен, архив) | `/Users/tehnoezh/Documents/Radar/liquidation_engine_v2/` | `/opt/radar/` (старые файлы, вытеснены v3) |
| v3 DB | — | `/opt/radar/db/liquidation_engine_v3.db` |
| v2 DB (архив) | — | `/opt/radar/db/liquidation_engine_v2.db` |

**Why:** v2 и v3 оба деплоятся в `/opt/radar/`. При деплое нужно брать `liquidation_engine_v3/`, НЕ `liquidation_engine_v2/`. Ошибка → задеплоишь v2 поверх v3.

## Команда деплоя v3

```bash
rsync -av --delete \
  --exclude='__pycache__' --exclude='.env' --exclude='le-key.pem' \
  --exclude='logs/' --exclude='venv/' \
  --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
  --exclude='contracts/' \
  -e "ssh -i /Users/tehnoezh/Documents/Radar/liquidation_engine_v2/le-key.pem" \
  liquidation_engine_v3/ ubuntu@3.21.95.71:/opt/radar/
```

Ключ SSH живёт в папке v2 (`le-key.pem`) — это нормально, ключ не переехал.
`--delete` обязателен — удаляет устаревшие v2-файлы с сервера.

## Инстанс Ohio

- **Тип:** `c6i.large` (2 vCPU, 4GB) — даунгрейд с c6i.xlarge 2026-06-03
- **Стоимость:** ~$67/мес (было $129)
- **RTT sequencer:** 2.5ms (та же us-east-2b AZ)

**Why:** v3 asyncio hot path потребляет ~40-50% vCPU в steady state (vs v2's 68%). На 2 vCPU ~25% утилизация. Безопасно.

## Сервис на сервере

Сервис `radar.service` остался тем же, путь `/opt/radar/main.py` тем же. Просто теперь там лежит v3-код.

## БД v3

- Путь: `/opt/radar/db/liquidation_engine_v3.db`
- Заёмщики мигрированы из v2: 184,837 total (25,953 active / 158,884 inactive)
- Флаги `is_active` синхронизированы с v2 (убраны 35,016 ложных активных)

## Текущий статус

- v2: **остановлен** (`sudo systemctl stop radar` 2026-06-03)
- v3: **LIVE**, radar.service active, PID стартует после каждого рестарта
- cross_pool_arb: работает отдельно (`radar-arb.service`)
