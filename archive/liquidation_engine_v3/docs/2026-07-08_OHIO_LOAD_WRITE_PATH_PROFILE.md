# 2026-07-08 Ohio Load / GIL / Write Path Profile

Проверка выполнена для live-сервера Ohio из `.claude/OHIO.md`:

- сервис: `radar`
- путь на сервере: `/opt/radar`
- проект: `liquidation_engine_v3`
- окно диагностики: примерно `2026-07-08 14:54-15:05 UTC`

## Короткий вывод

Сервер не выглядит как упёршийся в GIL или CPU. Основная текущая проблема по нагрузке - write amplification в отдельную SQLite-базу dashboard snapshot:

`/opt/radar/db/watchlist_live.db`

Главный writer - `services/watchlist_snapshot_publisher.py`: каждые 2 секунды он делает полный rewrite таблицы `watchlist_live` через `DELETE FROM watchlist_live` + `INSERT OR REPLACE` всех строк watchlist. При размере snapshot около 5374 строк это даёт постоянную физическую запись в WAL, хотя размер файла почти не растёт.

Также обнаружено, что logrotate для `/opt/radar/logs/engine_*.log` не настроен.

## Состояние сервиса

На момент проверки:

- `radar` active, без рестартов.
- `ActiveEnterTimestamp`: `Sat 2026-07-04 19:05:57 UTC`.
- `MainPID`: `616205`.
- `TasksCurrent`: `109`.
- RAM процесса: около `966 MB - 1.0 GB`.
- CPU процесса: примерно `25-35%` в моментных замерах.
- load average: около `1.0` на `2 vCPU`.
- `NRestarts=0`.

Системные признаки CPU saturation не подтвердились:

- CPU idle в сэмплах держался примерно `75-90%`.
- CPU pressure: `full=0`.
- memory pressure отсутствовал.
- swap есть, но активного memory pressure не видно.

## GIL / Python Threads

`py-spy` и `pidstat -t` не показали один поток, который постоянно держит CPU/GIL.

Наблюдения:

- `py-spy dump --nonblocking` в моментных snapshots ловил активные потоки `breakdown`, `compound_refresh`, `attack_sweep_*`, `svr_apply`.
- Большинство активных stack traces были в Web3/RPC I/O (`requests`, `urllib3`, SSL read).
- Один snapshot поймал `active+gil` в `fetch_user_positions()` / `boundary_stats.bump()`, но повторные samples не подтвердили длительный CPU-bound цикл.
- По `pidstat -t` отдельные threads обычно держали единицы процентов CPU, местами около `5-7%`, но не 100%.

Вывод: GIL не главный bottleneck в наблюдаемом окне.

## RPC / Provider Signals

RPC-пул работает с fallback/reconnect, но логи показывают внешнюю нестабильность:

- `502 Bad Gateway` от RPC providers.
- `RemoteDisconnected`.
- WebSocket reconnect messages.
- `ATTACK_REFRESH sweep exceeded 10s - provider slow`.
- `oracle_poll_timeout`.
- `sentinel_timeout`.
- lag-события `>= 1s`.

За последние 2 часа на момент проверки:

- `provider slow`: около `10`.
- `oracle_poll_timeout`: около `6`.
- `sentinel_timeout`: около `95`.
- lag `>= 1000ms`: около `113`.
- максимальный замеченный lag: около `5809ms`.

Traceback/crash/OOM/database locked не обнаружены. Реальные error-level строки были похожи на внешние RPC/WS сбои с fallback/reconnect.

RPC-пул намеренно не менялся.

## Disk / Logrotate

Root filesystem:

- размер: `15G`
- занято: около `13G`
- свободно: около `1.9G`
- usage: `87%`

Логи:

- `/opt/radar/logs`: около `2.0G`.
- активный файл: `/opt/radar/logs/engine_2026-07-04.log`, около `174M` на момент проверки.
- `journalctl --disk-usage`: около `110.5M`.

Logrotate:

- `logrotate.timer` активен.
- В `/etc/logrotate.d` нет правила для `/opt/radar/logs/engine_*.log`.
- В `/var/lib/logrotate/status` нет entries для radar engine logs.

Вывод: системный logrotate есть, но radar file logs им не покрыты.

## Write Path Evidence

`pidstat -d -p 616205` показывал физическую запись процесса:

- 5-секундные окна: примерно `2.7-6.3 MB/s`.
- отдельный 30-секундный замер: `write_bytes` вырос примерно на `58-70 MB`.
- это около `1.9-2.3 MB/s` физической записи.
- `syscw` вырос примерно на `22k-25k` за 30 секунд, то есть сотни write syscalls/sec.

При этом:

- активный текстовый log за 30 секунд вырос только примерно на `9-13 KB`.
- `liquidation_engine_v3.db` почти не менялся в момент замера.
- открытыми у процесса были:
  - `/opt/radar/logs/engine_2026-07-04.log`
  - `/opt/radar/db/watchlist_live.db`
  - `/opt/radar/db/watchlist_live.db-wal`
  - `/opt/radar/db/watchlist_live.db-shm`

Основная `liquidation_engine_v3.db` в момент одного из open-file snapshots не была активным write target; текущая write pressure идёт в `watchlist_live.db` WAL.

## Root Cause: watchlist_live Full Rewrite

Файл: `services/watchlist_snapshot_publisher.py`

Ключевые места:

- `INTERVAL_SEC = 2.0`
- `_loop()` каждые 2 секунды вызывает `_build_rows(now)`.
- Затем выполняет:
  - `DELETE FROM watchlist_live`
  - `executemany(_INSERT, rows)`
  - writes в `snapshot_meta`
  - `conn.commit()`

Текущий snapshot:

- `snapshot_meta count`: `5374`
- `watchlist_live` rows: `5374`

Это означает полный rewrite примерно 5374 строк каждые 2 секунды. Даже если итоговый размер WAL держится около `3 MB`, страницы постоянно перезаписываются и checkpoint/reuse дают физическую запись на EBS.

Этот writer изолирован от основной БД и hot path по смыслу, но по факту создаёт постоянную I/O нагрузку на тот же root EBS volume.

## Boundary Stats

За последние 90 минут было около 90 samples `[BOUNDARY_STATS]`.

Агрегаты по частоте:

| stream | avg/min | max/min | смысл |
|---|---:|---:|---|
| `pos_onchain_hf` | ~3024 | 3923 | `record_onchain_hf` |
| `presign_store` | ~2630 | 4160 | updates in `presigned_tx_cache` |
| `pos_precompute` | ~1778 | 2982 | updates to precompute fields |
| `pos_liq_refresh` | ~1029 | 1428 | liq price refreshes |
| `same_asset_seed` | ~997 | 1290 | same-asset seed loop position updates |
| `wl_upsert` | ~700 | 1211 | watchlist add/update |
| `wl_evict` | ~682 | 1310 | watchlist eviction |
| `requeue_warm` | ~495 | 593 | warm requeue |
| `pos_corr` | ~411 | 712 | correlation ratio recompute, only in samples where present |
| `requeue_hot` | ~182 | 357 | hot requeue |
| `notify_update` | ~100 | 157 | price notification updates |

Interpretation:

- These counters are in-memory mutation / boundary traffic counters.
- They are not themselves disk writes.
- They explain why a full watchlist snapshot every 2 seconds is expensive: the live state churn is high, and the dashboard writer serializes the whole resulting state repeatedly.

## Recommended Fixes

### Immediate, low-risk

1. Add logrotate for `/opt/radar/logs/engine_*.log`.
2. Raise `INTERVAL_SEC` in `watchlist_snapshot_publisher.py` from `2.0` to `10.0` or `15.0` if dashboard freshness allows it.
3. Consider `wal_autocheckpoint` tuning only after reducing full rewrites; checkpoint tuning alone will not remove write amplification.

### Better structural fix

Replace full snapshot rewrite with incremental publishing:

- maintain previous row hash by `(borrower, protocol)`;
- `INSERT OR REPLACE` only changed rows;
- `DELETE` only rows that disappeared;
- update `snapshot_meta` each tick;
- avoid `DELETE FROM watchlist_live` on every loop.

This preserves dashboard semantics while reducing write volume when only a subset of watchlist rows changes.

### Alternative if dashboard can tolerate stale data

Keep full rewrite but make it adaptive:

- `2s` interval only during high-risk windows or when HOT count changes;
- `10-30s` interval during normal periods;
- force snapshot after major watchlist changes if needed.

## Non-Findings

These were checked and did not look like primary causes in the observed window:

- GIL saturation.
- Full CPU saturation.
- Memory pressure / OOM.
- SQLite `database is locked`.
- Process crash loop.
- Main database file growth.

