# Пайплайн v3 как он есть — карта территории

**Составлено:** 2026-09-22 по фактическому коду `liquidation_engine_v3` (master `ba8d7ce9`)
и живому процессу на Ohio (PID 1883827, старт 2026-09-21 15:16 UTC).
Всё, что ниже — факт с `file:line` либо замер. Проектных предложений в этом файле нет.

---

## 1. Масштаб

| | |
|---|---|
| Python-кода (без venv/тестов) | **60 576 строк** |
| `config.py` | **1 984 строки** (150 КБ) |
| `main.py` | 845 строк |
| `workers/` | 19 568 строк, 36 файлов |
| `services/` | 10 375 строк |
| `db/database.py` | 2 857 строк, 108 функций, **99 × `with get_connection()`** |
| Воркеров в реестре `main.py` | **40** (в документе 06-10 было 34, в аудите 06-12 — 36) |
| Тредов в живом процессе | **113** (было 137 до выключения публикатора) |
| Протоколов | Aave v3, Compound v3 (Comet), Morpho Blue |

---

## 2. Три слоя: HOT / WARM / COLD

Разделение **уже размечено в коде** — комментариями в реестре воркеров
`main.py:468-522`. Это готовый шов для сплита процессов, а не новая выдумка.

```
main.py:470  # ── WARM: Price feeds ──────────────────────────
main.py:479  # ── WARM: HF computation ──────────────────────
main.py:483  # ── HOT: Gate chain + fire ────────────────────
main.py:486  # ── COLD: Borrower discovery + breakdown ──────
main.py:498  # ── COLD: Watchlist maintenance ───────────────
main.py:506  # ── WARM: DEX / liquidity monitoring ──────────
main.py:510  # ── WARM: Market signals ──────────────────────
main.py:514  # ── MISC ─────────────────────────────────────
main.py:519  # ── Sequencer feed ───────────────────────────
```

### 2.1 HOT — один event loop, один тред

`workers/sniper_loop.py:825` — `sniper_loop()` = `asyncio.run(hot_main())`.
`hot_main()` (`sniper_loop.py:708`) поднимает **семь корутин одним `gather`**
(`sniper_loop.py:814`):

```
price_feed_loop        Chainlink WS + inline _scan_watchlist
oracle_logs_loop       async getLogs — подтверждение раунда
sequencer_feed_loop    aiohttp WS к секвенсеру
_broadcast_keepalive   HTTP keep-alive по путям вещания
_scan_loop             основной отбор кандидатов → _try_execute_aio
_maintenance_loop      GC, Kairos, gas poll 5s, kill switch
_pre_event_loop        PRE_EVENT fast lane
```

Цель по латентности, записанная в docstring `sniper_loop.py:18`:
**цепочка гейтов < 2 мс**, send p50 ~15 мс.

Сопутствующий тред — `services/receipt_collector.py` (воркер `sniper_receipt`).
Он двунаправленно сцеплен с HOT через `execution_state` (claims/nonce/revert-блоки),
cooldowns (читаются Gate 0 каждый тик) и сеет `Position.onchain_hf`.
**Разорвать эту пару нельзя** — обоснование в `v3/docs/refactor/2026-06-10_*.md` §5.2.

`gc.disable()` вызывается в `hot_main` (`sniper_loop.py:812`); сборка — вручную
в `_maintenance_loop` и в отдельном `gc_daemon` (`main.py:632`).

### 2.2 WARM — фиды и вычисление HF

`price`, `cex_price`, `oracle_tx`, `svr_apply`, `hf`, `hf_cross`, `decision`,
`dex_liquidity`, `util_monitor`, `uniswap_ws`, `fragility`, `gmx_signal`,
`protocol_state`, `sequencer_feed` A и B.

🔴 **Дубли sync/async существуют сегодня** (`v3/docs/refactor/…` §2.3, проверено):
цены, sequencer feed и oracle confirm имеют и sync-тред (обслуживает WARM/COLD),
и async-корутину внутри `hot_main` (обслуживает HOT). Это не дефект сплита —
это его предпосылка: после разделения каждый процесс оставляет свой комплект,
новой подписки не появляется.

### 2.3 COLD — обнаружение заёмщиков и breakdown

`scanner`, `hf_batch`, **`breakdown` ×4**, `refresh`, `attack_refresh`,
`same_asset_seed`, `predictive_arm`, `stale_hf_evict`, `interest_accrual`,
`near_cascade`, `crash_promotion`, `watchdog`, `event_listener`,
`aave_state_listener`, `aave_state_worker`, плюс по квартету на Compound и Morpho
(`*_discovery`, `*_subgraph`/`*_census`, `*_ws`, `*_refresh`, `*_attack`, `*_hf`).

**COLD — самый дорогой слой.** По замеру ([02](02_MEASUREMENTS.md) §3):
`breakdown×4` = 35.2% CPU процесса, вдвое больше всего горячего пути.

---

## 3. Поток данных

```
                      ┌─────────────── COLD ───────────────┐
  Aave/Compound/      │ borrow_scanner, *_discovery,       │
  Morpho события  ───►│ subgraph_sync, bootstrap           │
                      └──────────────┬─────────────────────┘
                                     ▼
                       queues/borrowers_queue.py  (PriorityQueue HOT/WARM/COLD,
                                     │             единственный потребитель — hf_batch)
                                     ▼
                              hf_batch_worker        Multicall3 → on-chain HF
                                     │
                                     ▼
                       queues/positions_queue.py  (PriorityQueue, дедуп + backpressure)
                                     │
                                     ▼
                       position_breakdown_worker ×4   ← 35% CPU
                         разбор позиции, liq_price,
                         pre_calldata, pre_profit
                                     │
                                     ▼
                   ┌─── ОБЩЕЕ ПАМЯТНОЕ СОСТОЯНИЕ (in-process) ───┐
                   │ watchlist_by_asset / by_debt                │
                   │ Position-объекты (~45 __slots__, мутируются │
                   │   in-place caждые ≤10s)                     │
                   │ liquidation_index (heapq на актив)          │
                   │ presigned_tx_cache (TTL 25s)                │
                   │ price_cache / oracle_price_cache            │
                   │ execution_state, availability, balancer…    │
                   └──────────────────┬──────────────────────────┘
                                      ▼
                       ┌──────────── HOT ────────────┐
                       │ _scan_loop → get_nearest()  │
                       │ _try_execute_aio (16 гейтов)│
                       │ _do_broadcast_aio           │
                       └──────────────┬──────────────┘
                                      ▼
                       arb1-sequencer.arbitrum.io (2.3 мс)
                                      │
                                      ▼
                            receipt_collector → cooldowns, nonce
```

### 3.1 Watchlist-принцип

Система не проверяет все позиции. Фильтр — `HF < 1.05` либо `distance_to_liq < 3%`.
Индексация: `watchlist_by_asset` (актив → заёмщики) и `watchlist_by_debt`.
Один заёмщик может быть в нескольких индексах.

HF считается как `price / liq_price`, а не пересчётом
`collateral_value * LT / debt` — формула кэшируется в `Position.liq_price`,
и именно её свежесть охраняют гейты.

### 3.2 Пороги свежести = требования к лагу при сплите

Эти пороги уже в коде, их не надо изобретать — они и есть бюджет репликации:

| Что | Порог | Кто требует |
|---|---|---|
| `liq_price_updated_at` | ≤ 120 с | Gate 9 |
| `onchain_hf_at` | ≤ 15 с | sweeper / path_s |
| presign | TTL 25 с | `presigned_tx_cache` |
| `PRE_COMPUTE_TTL` | 180 с | precompute-поля |

---

## 4. Разделяемое состояние — главная связность

Детальная карта — `v3/docs/refactor/2026-06-10_HOT_PATH_PROCESS_SPLIT.md` §4.
Она верифицирована аудитом 2026-06-12 и **остаётся точной**. Краткая суть:

Связность HOT с остальными — **не очереди, а живые объекты**. HOT читает
Position-объекты, которые `attack_refresh` и `breakdown` мутируют in-place
(включая `bytes` calldata), и presigned TX, которые `decision_worker`
перезаписывает каждые ≤25 с.

🔴 Следствие: «передать watchlist один раз» при сплите нельзя — нужен
**непрерывный поток обновлений** с той же свежестью (§3.2).

### 4.1 Вызовы cold-кода из горячего пути

Гейты вызывают COLD-код **как библиотеку**, внутри одного интерпретатора
(`…2026-06-10_*.md` §4.3):

| Вызов | Откуда | Что внутри |
|---|---|---|
| `_precompute_position` | Gate 6/7/13 (`sniper_gates.py:1039,1102,2071`) | profit_simulator + calldata — in-memory, ~1 мс |
| `_try_presign` | `sniper_gates.py:1067,1146` | ECDSA 🔺 **~8 мс на проде, 3.7 мс на пустой машине** (coincurve, GIL отпускается) |
| `_try_direct_hf_update` | `sniper_gates.py:409` (`_emergency_liq_refresh`) | 🔴 **RPC** getUserAccountData |
| `_fetch_borderline_hf` | `sniper_gates.py:428`, вызов `:798` через `to_thread` | 🔴 **RPC**, уже изолирован |

🔺 **Правка 23.09 (S15).** Номера строк выше пересняты с кода — прежние (758/837/300)
устарели. Содержательная поправка одна: `_fetch_borderline_hf` **не является** вызовом
cold-кода — он определён в самом `sniper_gates.py` и ходит по собственному
`requests.post(timeout=0.5)`, то есть границу процессов не пересекает. Кто из этой
таблицы куда уезжает при сплите — [09_SPLIT_DESIGN.md](09_SPLIT_DESIGN.md) §6.1.

🔴 **И одна поправка по существу:** `_try_presign` вызывается не только отсюда. Всего
вызовов пять, и **четыре из них — в COLD** (`position_breakdown_worker.py:577`,
`attack_window_refresh_worker.py:1020`, `price_worker.py:460`, сам `decision_worker`).
Подпись сегодня делается преимущественно в холодном слое, а гейты её лишь догоняют.

При сплите чистый compute (`profit_simulator`, `calldata_encoder`,
`close_factor`) импортируется HOT-процессом **как код**, не как тред.
Изоляции требуют только две RPC-ветки.

🔺 **Поправка 23.09 (S24).** Цифра «~8 мс» — с нагруженного прода. На пустой машине
`c6i.large` того же типа весь `_try_presign` (5 операторов × окно 2 = **10 подписей**)
стоит **3.69 мс p50**, одна подпись — 0.365 мс; на Graviton4 `c8g.large` — **2.50 мс**.
Значит примерно **половина наблюдаемых 8 мс — это не криптография, а GIL и очередь
на нагруженном интерпретаторе**, то есть довод за сплит. Числа и методика:
[08_BASELINE.md](08_BASELINE.md) §4. Перезамер под нагрузкой — S20, после S19.

---

## 5. Слой БД — и почему он определяет всё остальное

### 5.1 Connect-per-call

`db/database.py:36-61`:

```python
@contextmanager
def get_connection():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    ...
    finally:
        conn.close()          # ← НОВОЕ соединение на каждый из 99 вызовов
```

Каждый вызов — полный жизненный цикл соединения. В WAL-режиме закрытие
**последнего** соединения заставляет SQLite сделать полный чекпойнт и удалить
`-wal`. При 113 тредах это происходило непрерывно.

Замер, подтверждающий механизм ([02](02_MEASUREMENTS.md) §2): файл
`liquidation_engine_v3.db-wal` **мерцал** — то есть, то нет; `fuser` по основной
БД возвращал пусто на работающем движке.

✅ **Изменено 22.09 (`db173205`, `FIX-WAL-KEEPER`).** `get_connection()` выше — **тот же
самый**, и все 99 call-sites тоже: connect-per-call как модель работы с БД никуда не делся.
Рядом появился `_KEEPER` — одно постоянно открытое соединение на процесс
(`db/database.py:64-90`), которое не даёт счётчику соединений упасть до нуля и тем
**отменяет звено «последнее соединение → полный чекпойнт + усечение»**.
Keeper ничего не читает и не пишет, транзакций не открывает, локов не держит.
🔴 Он воздерживается, пока файл БД пуст: SQLite прикрепляется к файлу лениво, и соединение
на несозданной БД держателем не считается. Результат на проде — [02](02_MEASUREMENTS.md) §2.7.1.

🔔 Для карты связности это значит: **слой БД по-прежнему один файл с 99 call-sites**, и
Блок B (Postgres) затрагивает ровно столько же, сколько затрагивал до Фазы A.

### 5.2 Хорошая новость: слой изолирован

Все 99 обращений к SQLite — **внутри** `db/database.py`. Снаружи модуль
используется только через функции-API (`db.insert_execution_attempt(...)` и т.п.).
Единственные внешние упоминания `get_connection` — в тестах.

🎯 Это значит, что переход на Postgres затрагивает **один файл**.
Ровно так это и было сделано в le-base — см. [05_POSTGRES_MIGRATION.md](05_POSTGRES_MIGRATION.md).

### 5.3 Что в базе

| Таблица | Строк | Рост |
|---|---|---|
| **`pipeline_latency`** | 5 925 094 на 22.09 | ~~+674 000/сут~~ → ✅ **0** с 22.09 (`PIPELINE_LATENCY_ENABLED=false`, F2). Остаток дотает `purge_old_telemetry(days=7)` |
| `borrowers` | 187 525 | статично |
| `worker_health` | 46 103 | 0 |
| `price_updates` | 32 260 | +2 880/сут |
| `orderflow_signals` | 31 090 | +5 760/сут |
| `positions` | 19 994 | — |
| **`liq_gate_skips`** | **1 016 476** | +20 160/сут |
| `missed_liquidations` | 1 791 | — |
| `executions` | 380 | — |
| `execution_attempts` | 837 | — |

Файл — **1.17 ГБ** (285 781 страниц × 4096 Б), из них 19 177 страниц (78 МБ) во
freelist. Ротация есть — `purge_old_telemetry(days=7)` (`database.py:1564`),
но `VACUUM` сознательно не делается (залочил бы БД на ~30 с).

---

## 6. Инфраструктурные защиты, которые нельзя потерять при рефакторинге

Это не украшения — каждая стоит документированного инцидента.

| Защита | Где | Инцидент-источник |
|---|---|---|
| `web3_lock_fix` — применяется **до** первого провайдера | `main.py:14`, `core/web3_lock_fix.py` | дедлок web3 01–05.09: 27 тредов, 4 суток без выстрелов |
| `busy_timeout=30000` | `database.py:49` | FIX-DB-LOCK-30S, полночь 04.07: лок убил breakdown×4 |
| `worker_supervisor`, 19 воркеров под надзором | `main.py:539-581` | FIX-SUPERVISE-ALL, 04.07: тихая смерть на 15 ч |
| `liveness_watchdog` — сторож **живости**, не `is_alive()` | `main.py:474` | дедлок 01.09: залипший тред для ОС жив |
| `mallopt(M_ARENA_MAX=2)` | `main.py:637` | фрагментация арен glibc |
| `gc_daemon` — полный gen2 раз в 10 мин | `main.py:632` | RSS-течь gen2 |
| backpressure в обеих очередях | `positions_queue.py:38-46`, `borrowers_queue.py:10-13` | OOM 24.05 (16 423 живых записей); блокировка HOT на ~3 ч 28.05 |
| kill switch | `core/kill_switch.py` | 50 tech-ревертов ×2 → soft-pause |

🔴 **Чек-лист сохранности этих восьми пунктов обязателен на каждой фазе плана.**

---

## 7. Что уже вынесено из горячего пути (не переделывать)

Коммиты `1e780bf9` и `8224133a` от 2026-06-12, в проде:

- forensics-записи в SQLite → очередь → тред `_forensics_drain_loop`
  (sqlite больше не вызывается из event loop);
- `KillSwitch.check()` и почасовой баланс Kairos → `to_thread`;
- три event loop слиты в один (`_aio_loop` и мёртвый `_oracle_aio_loop` удалены) —
  убран `run_coroutine_threadsafe`-хоп из самой латентно-критичной точки;
- нативная побудка `wait_for_update_aio` через `call_soon_threadsafe`
  вместо `to_thread` на каждый ценовой тик;
- `apply_update(pos, _stream=..., **fields)` — единый сеттер мутаций живых
  Position (`cache/position_cache.py:110`), готовая точка перехвата для репликации;
- `cache/boundary_stats.py` — счётчики всех потоков через будущую границу.

Последний пункт особенно важен: он **уже собрал данные**, которых ждал Этап 2
сплита. См. [02](02_MEASUREMENTS.md) §6.
