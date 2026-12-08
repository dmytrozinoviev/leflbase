---
name: feedback-bot-turkish-time
description: "TG-бот arb_engine_base — всё время и суточные расчёты по Турции (UTC+3), engine/tz.py; новые сообщения/сутки — только через TZ"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 4ea29f6f-04e6-4d4a-a288-16599815ea2b
  modified: 2026-12-01T07:48:05.553Z
---

Владелец 01.12.2026: в TG-боте движка всё время и все расчёты по суткам — по турецкому времени (UTC+3), ему так проще читать.
Сделано в коммите d6e9840d (ветка arb-engine-base): модуль `engine/tz.py`. Сутки — 00:00–24:00 по Турции (= 21:00 UTC).
Журналы fills_/rplain_/arbs_ по-прежнему лежат в файлах по дням UTC и читаются по времени сделки (`TZ.utc_shards`,
`R.fills_day`). Лимиты ключевых RPC считаются по суткам провайдера (UTC).

**Why:** владелец живёт в Турции; UTC в сводках сбивал с толку.
**How to apply:** любой новый текст в TG, «сегодня/вчера/сутки», час сводки — через `engine/tz.py` (TZ.day/TZ.fmt/TZ.today_start),
не через `time.gmtime`. Часы в конфиге — `*_hour_tr`. Время в обычном разговоре владельцу тоже лучше давать по Турции (или оба).
