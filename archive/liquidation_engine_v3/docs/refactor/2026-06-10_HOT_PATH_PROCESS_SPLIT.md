# Вынос hot path в отдельный процесс — анализ и план

> **Дата:** 2026-06-10. Составлено по фактическому коду v3 (master 91092b44).
> Разделы 1–6 — строго факты с file:line. Раздел 7+ — проектное предложение,
> выведенное из этой карты связности; новых сущностей, которых нет в коде, не вводится —
> где данных не хватает, стоит пометка «замерить».
>
> **2026-06-12 — независимый аудит (разделы 10–13):** все ключевые утверждения
> разделов 1–6 верифицированы по коду; найдены 4 пробела в проекте границы (§11),
> снят вопрос инстанса — **сплит делается на текущем c6i.large**, без апгрейда
> (§12, замеры с прода); ревизованный порядок работ — §13.
>
> **2026-06-12 (вечер) — Этапы 0.1/0.2/0.3/1.1/1.2 ВЫПОЛНЕНЫ и задеплоены**
> (`1e780bf9`, `8224133a`): единый event loop, sqlite вне hot loop, нативные
> побудки, boundary-счётчики, сеттеры Position, sysstat. Журнал — §14.
> До Этапа 2 (сплит): py-spy + сутки счётчиков + эпизод волатильности.

---

## 1. Зачем: GIL — измеренный потолок текущей архитектуры

Факты из кода и замеров:

- `workers/sniper_oracle.py:108-113`: «_call_ms — wall-time вокруг await, в него входит
  ожидание GIL/event loop (замер 2026-06-10 с Ohio: реальная сеть 60–230ms на ВСЕХ
  провайдерах, а изнутри бота — спайки 1.1–2.9s на тех же запросах = contention
  одиночного loop-треда с sync-тредами на 2 vCPU)». Из-за этого `_READ_ROTATE_SLOW_MS`
  поднят 1000→2500 — бот банил провайдеров за собственный GIL.
- Аудит пролива 2026-06-05: SENTINEL_LAG 2–7s при здоровой сети; пики lag совпадают
  с волатильностью — т.е. с моментами максимальной загрузки sync-воркеров
  (hf_batch, breakdown×4, attack_refresh).
- Память проекта (`project_cpu_throttle_root_cause.md`): на t3.medium attack_refresh
  timeouts были CPU starvation, не RPC. Текущий сервер — c6i.large, **2 vCPU**.

Вывод (см. §6 ниже): event loop hot path делит GIL с ~34 sync-воркерами одного
процесса. asyncio убрал тред-хопы внутри hot path (v2: ~330ms GIL/тик → v3: <2ms
gate chain), но не защищает от чужих тредов. Вынос в процесс — единственный способ
дать hot path выделенный GIL (и выделенное ядро).

---

## 2. Текущая топология процесса (факт)

Один процесс Python (`main.py`), внутри:

### 2.1 Supervisor-воркеры (`main.py:454-499`, threading.Thread daemon)

34 воркера в списке `workers`, ключевые группы:

```
WARM feeds:   price, cex_price, oracle_tx, sequencer_feed A, sequencer_feed B, uniswap_ws
HF/decision:  hf, hf_cross, decision
HOT:          sniper_loop (= asyncio.run(hot_main())), sniper_receipt (receipt_collector_loop)
COLD:         scanner, hf_batch, breakdown×4, refresh, attack_refresh,
              interest_accrual, near_cascade, crash_promotion, watchdog,
              event_listener, aave_state_listener, aave_state_worker
DEX/signals:  dex_liquidity, util_monitor, fragility, gmx_signal, protocol_state
MISC:         radar, pressure, adaptive_trigger, liq_analytics
```

Плюс служебные треды: `worker_supervisor` (main.py:546), `gc_daemon`/`malloc_trim`
(578/592), bootstrap/subgraph/burn_scan/daily_report/cache_integrity (652-681),
`tg_notifier` (tg/notifier.py:104), `gate_skip_drain` (sniper_loop.py:670).

### 2.2 Три asyncio event loop (факт)

| Loop | Где живёт | Что исполняет |
|---|---|---|
| **hot_main** | тред `sniper_loop` → `asyncio.run(hot_main())` (sniper_loop.py:714) | price_feed_loop, oracle_logs_loop, sequencer_feed_loop, _scan_loop, _maintenance_loop, _broadcast_keepalive_aio, _run_pre_event_fast_lane (gather, sniper_loop.py:695-703) + create_task: _oracle_poll_and_fire / _oracle_poll_sentinel / borderline to_thread |
| **_aio_loop** | daemon-тред `sniper_broadcast_aio` (sniper_broadcast.py:74-81) | `_do_broadcast_aio` (aiohttp sessions); hot_main шлёт сюда через `run_coroutine_threadsafe` |
| **_oracle_aio_loop** | daemon-тред `sniper_oracle_aio` (sniper_oracle.py:67-77) | **пустой** — `start_oracle_async_workers` (sniper_oracle.py:1207) объявлен как «Phase 3: только fallback если hot_main() не запущен», вызовов вне модуля нет |

В коде уже зафиксировано направление слияния: sniper_broadcast.py:71 «В Фазе 3 этот
loop станет главным event loop процесса»; sniper_oracle.py:16 «Фаза 3: _oracle_aio_loop
сливается с _aio_loop из sniper_broadcast в единый event loop».

### 2.3 Дубли sync/async (факт, важно для границы)

- **Цены**: sync `price_worker` (тред) И async `price_feed_loop` (hot_main) — оба
  пишут `update_oracle_price`/`update_price`/`notify_update`.
- **Sequencer feed**: sync `sequencer_feed_worker` A+B (треды) И async
  `sequencer_feed_loop` (hot_main) — все используют общий
  `services/sequencer_feed._process_message()` (sniper_oracle.py:1235).
- **Oracle confirm**: sync `oracle_tx_worker` (тред, 250ms) И async `oracle_logs_loop`
  (hot_main, 250ms) — оба ставят `set_onchain_round_seen`.

---

## 3. Состав hot path (что переносится)

Модули, исполняемые в hot_main / _aio_loop:

- `workers/sniper_loop.py` (714 строк) — hot_main, _scan_loop, _maintenance_loop
- `workers/sniper_gates.py` (1825) — `_try_execute_aio` (16 гейтов), `_try_execute_batch_aio` (B-0..B-6), borderline-чеки
- `workers/sniper_oracle.py` (1310) — price_feed_loop, oracle_logs_loop, sequencer_feed_loop, fast lane, poll_and_fire, sentinel
- `workers/sniper_broadcast.py` (1011) — _do_broadcast_aio, fire/forensics корутины, aiohttp-сессии
- `workers/sniper_state.py` (23) — константы

Плотно связанный с ними тред (см. §5.2): `services/receipt_collector.py`
(`sniper_receipt` воркер).

---

## 4. Карта разделяемого состояния (полная, по факту импортов)

Все структуры — обычные Python dict/set/heap под `threading.Lock`, разделяемые
по ссылке внутри одного процесса. Для каждой указано: кто пишет ВНЕ hot path,
что читает/пишет hot path, и частота.

### 4.1 Входящие в hot path (читает hot, пишут sync-треды)

| Структура | Файл | Писатели вне hot | Что читает hot | Частота записи |
|---|---|---|---|---|
| `price_cache`, `oracle_price_cache`, `_oracle_updated_ts`, `_onchain_round_seen_ts`, `_oracle_round_id`, `_last_http_confirmed_price` | cache/price_cache.py:7-46 | price_worker, cex_price_worker, oracle_tx_worker, sequencer_feed A/B (+ сам hot из price_feed_loop/oracle_logs_loop/sentinel) | все oracle-гейты 10/11/12/12b/13/15/16, ws_lead | каждый WS-тик (Binance — шторм до 100/s, dedup в set), Chainlink ~по блоку события |
| `_price_event` + `_updated_assets` (threading.Event) | price_cache.py:360-385 | те же | `_scan_loop` ждёт через `asyncio.to_thread(wait_for_update, 2.0)` (sniper_loop.py:253) | каждый price-тик |
| `_oracle_fast_event` (oracle pending) | price_cache.py:331 | sequencer_feed | `wait_for_oracle_event` через to_thread (sniper_oracle.py:628) | каждый keeper TX |
| watchlist (`watchlist_by_asset`, by_debt) | cache/watchlist_cache.py:5-15 | breakdown×4, hf_batch, attack_refresh, crash_promotion, receipt_collector, debt_burn_scanner, watchdog и др. (28 модулей импортируют) | `get_positions`, `snapshot`, `get_positions_by_debt` — каждый тик | breakdown: десятки/мин; attack_refresh: до 100 позиций/10s |
| **Position-объекты (in-place mutation!)** | cache/position_cache.py:3-45 (~45 `__slots__`, включая `pre_calldata: bytes`, `pre_swap_path: bytes`) | attack_refresh (liq_price, onchain_hf), breakdown (все pre_*-поля), hf_worker (stable-debt touch `liq_price_updated_at`), receipt_collector (onchain_hf seed FIX-2.3) | гейты читают ~20 полей каждого кандидата напрямую из объекта | attack_refresh ≤10s цикл; breakdown 30–70s tier |
| `liquidation_index` (heapq per asset) | cache/liquidation_index.py:29-49 | hf_worker, breakdown, attack_refresh | `get_nearest(asset, 500/2000, ref_price)` — выбор кандидатов | при каждом add_position |
| `presigned_tx_cache` | cache/presigned_tx_cache.py:54-56 | decision_worker (`_try_presign`, ECDSA в треде), breakdown | `has_any`, `get(borrower, nonce, gas)` при fire | presign TTL 25s → перезапись каждые ≤25s на HOT-позицию |
| `availability_cache` | cache/availability_cache.py | aave_utilization_monitor (Multicall3, 5s) | Gate 1 | 5s |
| `balancer_depth` | cache/balancer_depth.py | aave_utilization_monitor | Gate BAL, B-4 | 5s |
| `dex_liquidity_model` (get_pool_tvl) | analysis/dex_liquidity_model.py | dex_liquidity_worker | Gate 2, inline precompute | 60s |
| `aggression_state` (AggressionProfile) | cache/aggression_state.py | fragility_worker | max_tx/min_profit/drift per tick, kill switch каскадный порог | по cascade_p |
| cooldowns + `_asset_pool_exhausted` + `is_batch_pair_blocked` | services/receipt_collector.py:128-151, 365-380 | receipt_collector | Gate 0 (`get_cooldowns`), B-0 | по каждому receipt |
| `core.kill_switch.EXEC_PAUSED_UNTIL` (module attr) | core/kill_switch.py:20 | KillSwitch.check() — вызывается из самого hot (_maintenance_loop, 10s) и читает **DB** (kill_switch.py:70,97,107) | `_scan_loop`/fast lane: `time.time() < _ks.EXEC_PAUSED_UNTIL` | 10s |
| `sniper_stats` (trigger multiplier, win rate) | cache/sniper_stats.py | сам hot пишет record_fire; читает тоже hot | скоринг кандидатов | per fire |
| `onchain_ratio` (`workers.price_worker.get_onchain_ratio`) | workers/price_worker.py (poll 15s, [PRICE] on-chain ratio polling) | price_worker тред | Gate 11 ③, `_batch_corr_member_ok` | 15s |
| `hf_velocity`, fragility state | analysis/hf_transition_detector, market_fragility_engine | hf_worker / fragility_worker | скоринг в _scan_loop | per HF event |

### 4.2 Исходящие из hot path (пишет hot, читают другие)

| Структура | Кто читает вне hot | Зачем |
|---|---|---|
| `execution_state` (claims `_claim_ts`, nonce, revert-блоки; cache/execution_state.py:4-117) | receipt_collector (clear_execution, reset_nonce, record_*_revert), decision_worker (is_executing) | claim lifecycle, nonce resync |
| `receipt_collector.submit(PendingTx)` (receipt_collector.py:355; вызовы sniper_broadcast.py:565,744,935) | receipt_collector тред | передача отправленного TX на receipt-контроль (включая `batch_borrowers` FIX-1.3) |
| `queues/positions_queue.add_addresses(PRIORITY_HOT)` (PriorityQueue, positions_queue.py:29; 8 вызовов из sniper_gates.py:772-1342, sniper_loop.py:405) | breakdown×4 | HOT-requeue после skip/fire |
| `sniper_targets.add_target` | attack_refresh (подсев onchain_hf для path_s) | sweeper/same-asset радар |
| `gas_cache.update_gas_price` | profit_simulator, breakdown (оценка затрат) | gas poll 5s живёт в _maintenance_loop (sniper_loop.py:150) |
| `oracle_price_cache` / `set_onchain_round_seen` / `notify_update` | hf_worker, attack_refresh, decision_worker и весь warm-слой | hot сам — один из писателей цен (price_feed_loop, oracle_logs_loop, sentinel) |
| `pre_event_state` (backoff) | receipt_collector (record_pre_event_revert) | PRE_EVENT backoff |
| **DB (sqlite, WAL)** — `db.insert_execution_attempt` / `update_execution_attempt_by_id` (sniper_broadcast.py:465,531,548,712,729,736,864,912,920) — **sync-вызовы из async-корутин forensics** | analytics, kill_switch, TG `/stats` | журнал попыток |
| `_gate_skip_queue` → `_gate_skip_drain_loop` (отдельный тред, sniper_loop.py:670) → DB | — | skip-статистика |
| TG `tg.notifier` — `_enqueue` → `queue.Queue(200)` → тред `tg_notifier` (notifier.py:24,104) | — | алерты; **неблокирующий** (очередь) |

### 4.3 Вызовы чужого sync-кода ИЗ hot path (не данные, а функции)

Это самая жёсткая связность — гейты вызывают код cold-слоя как библиотеку,
внутри одного интерпретатора:

| Вызов | Откуда | Что внутри |
|---|---|---|
| `position_breakdown_worker._precompute_position` | Gate 6 (sniper_gates.py:730), Gate 7 (:793), Gate 13 inline (:1328) | profit_simulator + calldata encode — in-memory (без RPC), ~1ms |
| `decision_worker._try_presign` | sniper_gates.py:758,837 | ECDSA ~8ms |
| `position_breakdown_worker._try_direct_hf_update` | sniper_gates.py:300 | **RPC** getUserAccountData |
| `_fetch_borderline_hf` | через `asyncio.to_thread` (sniper_gates.py:489-506) | **RPC** `requests.post(RPC_NATIVE)` (:328,367) |
| `profit_simulator.fire_swap_capacity_usd`, `dex_liquidity_model.get_pool_tvl`, `balancer_depth.has_sufficient` | sniper_gates.py:863,868,882,1665 | in-memory кэши |
| `analysis/calldata_encoder.encode_liquidate_many_balancer` | sniper_gates.py:1731 | in-memory |
| `aave_close_factor.compute_debt_to_cover_usd` | sniper_gates.py:677,860 | in-memory |

### 4.4 Блокирующие участки внутри hot event loop (факт)

- DB sqlite-записи в forensics-корутинах (§4.2) — `db.get_connection()` открывает
  соединение на каждый вызов (db/database.py:36-49), commit под WAL; sync-вызов
  держит loop.
- `KillSwitch.check()` в _maintenance_loop — 3 sqlite-чтения раз в 10s.
- `_maintenance_loop`: sync `Web3.HTTPProvider` для Kairos/операторских балансов
  (sniper_loop.py:114, hourly) и gas poll (5s).
- Мосты `asyncio.to_thread(wait_for_update / wait_for_oracle_event)` — каждый тик
  занимает поток default executor и проходит через GIL.

---

## 5. Следствия для границы процесса

### 5.1 Главная связность — не очереди, а разделяемые объекты

Hot path читает **живые** Position-объекты, которые attack_refresh/breakdown мутируют
in-place каждые ≤10s (включая `bytes` calldata), и presigned TX, которые
decision_worker перезаписывает каждые ≤25s. Это значит: при разрыве процесса нельзя
«передать watchlist один раз» — нужен непрерывный поток обновлений с той же
свежестью (Gate 9 требует `liq_price_updated_at ≤ 120s`, sweeper — `onchain_hf_at ≤ 15s`,
presign TTL 25s, `PRE_COMPUTE_TTL 180s`). Все пороги уже в коде — они и есть
требования к лагу репликации.

### 5.2 receipt_collector обязан переехать вместе с hot

Он двунаправленно сцеплен с execution_state (claims/nonce/revert-блоки),
pre_event_state, cooldowns (читаются Gate 0 каждый тик), сеет `Position.onchain_hf`
(FIX-2.3) и финализирует batch extras (FIX-1.3). Разрыв этой пары через IPC добавил
бы лаг ровно в цикл «fire → receipt → re-fire/cooldown», который сейчас работает
на общих структурах.

### 5.3 Фиды цен/oracle у hot уже свои

price_feed_loop, oracle_logs_loop, sequencer_feed_loop, oracle poll/sentinel — всё
уже внутри hot_main (§2.2). Sync-дубли (price_worker, oracle_tx_worker,
sequencer_feed A/B) обслуживают warm/cold-слой. После разделения каждый процесс
оставляет свой комплект — двойная подписка уже существует сегодня (§2.3),
новой не появляется.

### 5.4 Что НЕ переезжает

hf_batch, breakdown×4 (RPC-части), scanners, refresh, crash_promotion, dex_liquidity,
util_monitor, fragility, analytics, TG-бот, DB-владение — остаются в «cold»-процессе.
Но их **библиотечные функции** (§4.3: _precompute_position, _try_presign,
profit_simulator, calldata_encoder, close_factor) — чистый compute поверх кэшей и
импортируются hot-процессом как код, не как тред. Исключения с RPC внутри
(_try_direct_hf_update, _fetch_borderline_hf) уже изолированы: borderline и так
ходит через `to_thread` + собственный `requests.post`.

---

## 6. Целевая топология (предложение)

```
┌─ Процесс HOT (выделенный GIL/ядро) ──────────────────────────────┐
│ event loop (единый — слияние hot_main + _aio_loop + oracle_aio,  │
│ уже запланировано комментариями Фазы 3/4 в коде):                │
│   price_feed_loop, oracle_logs_loop, sequencer_feed_loop,        │
│   _scan_loop, fast lane, poll_and_fire/sentinel,                 │
│   _try_execute_aio/_batch, _do_broadcast_aio, _maintenance_loop  │
│ треды: receipt_collector, tg-форвардер, IPC-консьюмер            │
│ владеет: oracle_price_cache, execution_state, presign-реплика,   │
│   watchlist-реплика, liquidation_index, pre_event_state          │
└──────────────▲ входной поток ──────────────┬─ исходящий поток ───┘
               │                             ▼
┌─ Процесс COLD/WARM (текущий main.py минус sniper_*) ─────────────┐
│ все воркеры §2.1 кроме sniper_loop/sniper_receipt                │
│ владеет: DB (единственный писатель аналитики), borrowers/        │
│   positions_queue, TG-бот, subgraph, bootstrap                   │
└──────────────────────────────────────────────────────────────────┘
```

Потоки через границу (выведены из §4, направление → hot):

1. **position_update** — upsert/evict Position (все ~45 slots; bytes — как есть).
   Источники: breakdown, attack_refresh, hf_batch, crash_promotion. Бюджет лага —
   из порогов §5.1. Пик: attack_refresh 100 позиций/10s + каскадный breakdown.
2. **presign_update** — записи presigned_tx_cache (raw signed TX + nonce/gas метаданные).
3. **price/notify** — тики цен warm-слоя (CEX) + notify_update. On-chain цены hot
   берёт сам (§5.3); CEX-воллейп Binance уже дедуплицируется set'ом (price_cache.py:364).
4. **малые кэши** — availability (5s), balancer_depth (5s), pool_tvl (60s),
   aggression (редко), onchain_ratio (15s), hf_velocity/fragility.

Обратно (hot → cold):

5. **requeue** — то, что сейчас `positions_queue.add_addresses(PRIORITY_HOT)`.
6. **fire/attempt журнал** — то, что сейчас sync-insert в sqlite из forensics-корутин;
   уходит событием, пишет cold-процесс (заодно убирает блокирующий sqlite из event
   loop — §4.4).
7. **skip-stats, TG-алерты** (обе стороны уже очереди — §4.2).
8. **execution-события для TG/аналитики** (cooldown'ы и блоки остаются локальными
   в hot вместе с receipt_collector).

Транспорт здесь сознательно не выбран («не придумывать»): кандидаты —
unix socket / shared memory ring — требуют замера реальных частот потоков 1–3
на проде (см. Этап 0). В кодовой базе прецедентов IPC нет, выбор — отдельное решение.

---

## 7. Поэтапный план

### Этап 0 — замеры и подготовка (без изменения поведения)

- 0.1 Счётчики частоты записи через будущую границу: мутации Position
  (attack_refresh/breakdown), presign-записи, notify_update тики, requeue.
  Сутки прода → размерность транспорта.
- 0.2 Вынести sqlite из hot event loop уже сейчас: forensics-вставки
  (sniper_broadcast.py:465+) → внутренняя очередь → существующий паттерн
  `_gate_skip_drain_loop` (sniper_loop.py:670). Самостоятельная ценность
  независимо от процесса.
- 0.3 Слить три event loop в один (уже запланировано в коде: sniper_broadcast.py:71,
  sniper_oracle.py:16): убирает `run_coroutine_threadsafe`-мост hot→broadcast
  и мёртвый `_oracle_aio_loop`-тред.

### Этап 1 — формализация границы внутри одного процесса

- 1.1 Все мутации Position из cold-слоя — через единые функции-сеттеры (по образцу
  `record_onchain_hf` в position_cache.py из FIX-2.1), а не прямые присваивания
  полей. Это создаёт перехватываемую точку для репликации, ничего не меняя в рантайме.
- 1.2 То же для presigned_tx_cache (уже модульный API) и малых кэшей §6.4.
- 1.3 Inline-вызовы §4.3 с RPC (`_try_direct_hf_update`) — перевести на тот же
  `to_thread`-паттерн, что `_fetch_borderline_hf` (sniper_gates.py:489), либо
  заменить на add_target/requeue.

### Этап 2 — процесс

- 2.1 Новый entrypoint `hot_main_process` (= сегодняшний `sniper_loop()` +
  receipt_collector_loop + tg-форвардер + IPC), `main.py` теряет двух воркеров
  из списка (sniper_loop, sniper_receipt) и приобретает паблишер потоков 1–4 /
  консьюмер 5–8.
- 2.2 systemd: вторая unit (`radar-hot`) рядом с `radar`; деплой тем же rsync
  (код общий, различается entrypoint). Порядок старта: cold первым (bootstrap
  watchlist → начальный снапшот в hot), hot догоняется потоком.
- 2.3 Nonce/ключи: остаются только в hot (operator_pool/wallet импортируются только
  sniper_*, receipt_collector — оба в hot-процессе — и decision_worker._try_presign;
  presign при разделении подписывает cold → совместимость nonce обеспечена:
  `presigned_tx_cache.get(borrower, current_nonce, current_gas_wei)`
  (presigned_tx_cache.py:77) принимает nonce при чтении — sniper_gates.py:1402).
- 2.4 Kill switch: `EXEC_PAUSED_UNTIL` — локальный в hot; данные для check()
  (daily_loss из DB) приходят событием от cold вместо прямых sqlite-чтений.

### Этап 3 — пост-проверка

- Canary-замер `_call_ms` тех же sentinel/poll-вызовов до/после: цель — исчезновение
  спайков 1.1–2.9s (порог `_READ_ROTATE_SLOW_MS` можно будет вернуть 2500→~600).
- `taskset`/cpu affinity: hot-процесс на выделенное ядро (на c6i.large их 2 —
  возможно, разделение потребует c6i.xlarge; решается замером Этапа 0).

---

## 8. Риски / открытые вопросы

| # | Риск | Источник |
|---|---|---|
| 1 | Лаг репликации Position > порогов гейтов (Gate 9 120s — запас большой; sweeper 15s и presign 25s — жёсткие) | §5.1 |
| 2 | 2 vCPU: два процесса на двух ядрах не оставляют запаса; cold-слой и так упирался в CPU на каскадах | память: cpu_throttle_root_cause |
| 3 | Двойные WS-подписки (Lava/Alchemy) уже существуют (§2.3), но после split добавится ещё комплект у cold, если ему оставить price_worker — учесть лимиты провайдеров | RPC_MAP §7 |
| 4 | DB: единственный писатель — cold; hot шлёт события. Нарушение = возврат `database is locked` под WAL | db/database.py:36 |
| 5 | Краш-изоляция меняет семантику supervisor'а: сейчас `worker_supervisor` (main.py:546) перезапускает тред; для процесса нужен systemd `Restart=` + восстановление nonce (паттерн уже есть: nonce bootstrap sniper_loop.py:638-653) | §2.1 |
| 6 | Порядок деплоя двух unit'ов в волатильность — расширение деплой-дисциплины (фикс 1.9 аудита) | аудит 06-05 |

---

## 9. Краткое резюме

Hot path уже почти автономен: собственные фиды, собственный event loop, fire и
receipt-контроль. Его держат в общем процессе четыре вещи: (1) живые Position-объекты,
мутируемые cold-слоем in-place; (2) presigned TX от decision_worker; (3) пачка малых
кэшей с медленным циклом (5–60s — легко реплицируются); (4) sync-вызовы DB/TG прямо
из корутин. Пункты 3–4 устраняются дёшево и полезны сами по себе (Этап 0–1).
Пункты 1–2 — и есть проект границы: непрерывная репликация со свежестью,
заданной уже существующими порогами гейтов.

---

## 10. Аудит 2026-06-12 — верификация разделов 1–6 по коду

Независимая сверка документа с фактическим кодом (sniper_loop / sniper_oracle /
sniper_broadcast / sniper_gates / main.py / price_cache / db/database / kill_switch)
и с прод-сервером. Итог: **карта связности точна**, диагноз GIL подтверждён.

### 10.1 Подтверждено

- **GIL-замер реален** (sniper_oracle.py:111-117): сеть 60–230ms на всех провайдерах,
  изнутри бота спайки 1.1–2.9s на тех же запросах. `_READ_ROTATE_SLOW_MS=2500` —
  мы сознательно терпим до 2.5s собственной задержки в oracle-confirm пути, чтобы
  не банить здоровых провайдеров за свой GIL. Прямое нарушение принципа «самые
  быстрые»: sentinel/poll_and_fire — путь подтверждения раунда перед выстрелом.
- **Мёртвый `_oracle_aio_loop`**: тред стартует безусловно при импорте
  (sniper_oracle.py:78), `start_oracle_async_workers` никем не вызывается —
  пустой event loop крутится в проде.
- **Sync sqlite в hot event loop**: `_fire_batch_forensics_coro`
  (sniper_broadcast.py:712-742) и `_fire_forensics_coro` (:864+) — insert/update
  в корутинах hot_main; `db.get_connection()` открывает НОВОЕ соединение на каждый
  вызов (database.py:37). Плюс `KillSwitch.check()` из `_maintenance_loop` — 4–5
  sqlite-чтений каждые 10s (kill_switch.py:70-121) в event loop'е.
  Замечание: `_fire_async._do()` (single-fire старый путь) — daemon-тред, НЕ loop;
  блокируют loop именно batch- и coro-варианты forensics.
- **Gate chain чистая**: RPC внутри гейтов уже через `to_thread`
  (`_fetch_borderline_hf` sniper_gates.py:592, `_emergency_liq_refresh` :1053) —
  Этап 1.3 частично уже сделан.
- **GIL-хоп в пути выстрела**: fire идёт через `run_coroutine_threadsafe` в чужой
  тред `_aio_loop` (sniper_broadcast.py:783,979), которому нужно выиграть GIL,
  чтобы начать broadcast. Слияние loop'ов (Этап 0.3) убирает хоп из самой
  латентно-критичной точки — это аргумент сделать 0.3 раньше, а не «при сплите».

### 10.2 Расхождения с фактом (минорные)

- Воркеров уже **36, не 34**: с 2026-06-10 добавились `svr_apply`
  (svr_apply_scheduler) и `aave_state_worker` (main.py:455-501). Давление на GIL растёт.
- `coincurve 21.0.0` стоит в прод-venv → ECDSA-подпись в C (GIL в основном
  отпускается). Presign — НЕ главный GIL-пожиратель; главные подозреваемые:
  eth_abi-декод Multicall-батчей (hf_batch, breakdown×4, attack_refresh),
  JSON-парсинг крупных RPC-ответов и **тройной RLP-декод sequencer feed**
  (sync A + sync B + async в hot_main — все три декодируют каждый l2Msg batch).

---

## 11. Пробелы проекта границы (найдены аудитом, дополнить §6 перед Этапом 2)

1. **Поток nonce hot→cold отсутствует** в списке потоков §6 (п.5–8). Presign
   остаётся в cold (decision_worker), но nonce выделяет hot при fire. Presigned TX
   содержит nonce внутри подписанных байт — после каждого fire presigns этого
   оператора с устаревшим nonce становятся мусором, пока cold не узнает новый.
   Нужен явный стрим nonce-обновлений hot→cold, иначе presign-кэш будет
   систематически протухать в самые горячие моменты.
2. **Репликация Position — транзакционно по-позиционно, не по-полево.** Breakdown
   пишет ~10 полей согласованно (pre_calldata + pre_dtc_usd + pre_profit +
   liq_price + pre_use_balancer …). Если hot увидит новый pre_calldata со старым
   pre_dtc_usd — Balancer depth re-check и Gate 5 считают по рассинхронизированной
   паре. Сообщение репликации = снапшот всех ~45 слотов целиком.
3. **Семантика отказа репликации.** Для точности — fail-closed (репликация
   умерла → не стрелять по протухшим данным), но fail-closed без watchdog =
   «молча пропускаем всё». Обязательны: seq-номера с детекцией дыр,
   staleness-метрика на стороне hot, TG-алерт + systemd-рестарт пары.
4. **Дубли sequencer feed — сократить, не реплицировать.** После сплита sync A+B
   остаются в cold, где они hot'у не нужны (hot имеет свой async
   sequencer_feed_loop). Кандидат на выпил из cold: минус заметный кусок
   постоянного CPU (RLP-декод полного L2-потока ×2).

---

## 12. Вопрос инстанса — снят: сплит на текущем c6i.large (2026-06-12)

Первоначальная позиция аудита («сплит только вместе с c6i.xlarge») **отозвана**
после проверки данными. Две ошибки в её обосновании:

1. Память о CPU-голодании cold-слоя относилась к **t3.medium с 80% steal**
   (burstable, AWS отнимал ядра). c6i.large — fixed-performance, 2 полных ядра,
   steal=0 (подтверждено vmstat с прода). Перенос вывода со старого железа был
   неправомерен.
2. Неявно предполагался жёсткий pinning (`taskset` hot→ядро 0, cold→ядро 1),
   при котором cold теряет половину потолка. Pinning — опция, не обязательность.

### 12.1 Замер прода (Ohio, 2026-06-12, тихий рынок)

- Load average **0.60–0.66** на 2 ядрах; idle 28–70% по сэмплам; steal 0; wa ≤9%.
- Процесс radar: **~0.6–0.7 ядра**, 91 тред, реально греют CPU четыре
  (33% + 20% + 7% + 7% мгновенных), остальные 87 спят.
- **44–45k context switches/s** — цена тред-зоопарка, косвенное подтверждение
  GIL-чехарды.
- RAM: radar RES 286MB из 4GB — второй процесс (+интерпретатор ~150–250MB
  + реплики кэшей) помещается с запасом.
- ⚠️ **sysstat выключен** — истории пиков (каскад 06-05) не существует.
  Включить сбор — обязательная часть Этапа 0.1.

### 12.2 Арифметика, снимающая возражение «2 ядра не потянут»

Сплит не удваивает потребление CPU — перераспределяет то же самое. Hot-процесс —
почти всегда ожидание на epoll; собственное потребление — единицы процентов ядра
в тишину, оценочно 20–40% ядра в каскад. Без pinning cold получает не «одно ядро
вместо двух», а **«два ядра минус фактическое потребление hot»** ≈ 1.6–1.9 ядра
против 2.0 сегодня — потеря маргинальная. Сегодня в каскад cold и так делит CPU
с hot, только через GIL — хаотично и с худшим исходом для обоих.

Ключевое: **приоритеты ОС начинают работать только после сплита.** Внутри одного
процесса nice бессилен — GIL сериализует все 36+ тредов независимо от приоритетов.
После сплита ядро Linux вытесняет cold в пользу проснувшегося hot-треда за
микросекунды (`Nice=-10` + `CPUWeight` в systemd unit radar-hot). На тех же
2 ядрах hot получает гарантию латентности, которую апгрейд железа без сплита
не даёт вообще (GIL один на процесс, сколько ядер ни добавь).

### 12.3 Остаточный риск и его закрытие

Риск: пик каскада, когда cold сам способен съесть оба ядра (breakdown×4 +
crash_promotion 2000 + hf_batch) — тогда cold после сплита чуть медленнее
сегодняшнего на долю hot. Закрытие:

- **Без taskset** — только `CPUWeight`/`Nice` (мягкий приоритет, ядра общие).
- **Метрика-триггер вместо априорного апгрейда:** loop-lag heartbeat в hot
  (замер `await asyncio.sleep(0.1)` против wall-clock) + p95 возраста liq_price
  в cold. Деградация p95 свежести cold против бейзлайна после сплита →
  resize на c6i.xlarge (минуты, Elastic IP не слетает, полностью обратимо).
  Апгрейд — задокументированный fallback по метрике, НЕ условие сплита.

---

## 13. Ревизованный порядок работ (заменяет приоритезацию §7)

| Шаг | Содержание | Статус/условие |
|---|---|---|
| 1 | **Этап 0.2 + 0.3 немедленно** — самоценны, нулевой риск: (а) sqlite forensics + KillSwitch-чтения из event loop → очередь → drain-тред (паттерн `_gate_skip_drain_loop`), одно постоянное соединение вместо connect-per-call; (б) слияние трёх event loop'ов + выпил мёртвого `_oracle_aio_loop` — убирает GIL-хоп из пути выстрела (§10.1); (в) замена `to_thread(wait_for_update)` (sniper_loop.py:253) на нативную asyncio-побудку через `loop.call_soon_threadsafe` — минус два тред-хопа на каждый ценовой тик | ✅ **2026-06-12** (`1e780bf9`, задеплоено 09:19) |
| 2 | **Этап 0.1 замеры**: включить sysstat на Ohio; py-spy профиль (CPU по тредам + GIL-wait hot-треда) в ближайшую волатильность; счётчики частот мутаций Position / presign / notify через будущую границу | ✅ sysstat + счётчики **2026-06-12** (`8224133a`); ⏳ py-spy — ждёт волатильности |
| 3 | **Этап 1** (сеттеры Position / presign / малые кэши) + 4 дополнения границы из §11 (nonce-стрим, по-позиционные снапшоты, seq+watchdog+fail-closed, выпил sync sequencer feed A+B из cold) | ✅ сеттеры 1.1/1.2 **2026-06-12** (`8224133a`); 1.3 был сделан ранее; ⏳ 4 дополнения §11 — проектируются в Этапе 2 |
| 4 | **Этап 2 сплит на текущем c6i.large**: systemd radar-hot с `Nice=-10`/`CPUWeight`, без taskset; loop-lag + p95-freshness метрики с первого дня; fallback = resize по метрике (§12.3) | ⏳ ждёт: суток данных счётчиков + одного эпизода волатильности на новой архитектуре (обкатка 0.3 + py-spy + пики boundary_stats) |

Этапы 0.2/0.3 делать не «когда-нибудь перед сплитом», а сейчас: они снимают
измеримую часть GIL-спайков и нужны независимо от судьбы сплита.

---

## 14. Журнал выполнения

### 2026-06-12 — Этапы 0.1 / 0.2 / 0.3 / 1.1 / 1.2 выполнены и задеплоены

**Коммит `1e780bf9`** (REFACTOR-HOTPATH-0.2+0.3, деплой 09:19):
- 0.2: forensics sqlite (insert/update/receipt-submit) → `_forensics_drain_loop`
  (queue + daemon-тред, порядок job сохранён, overflow → inline); `KillSwitch.check()`
  и hourly Kairos-баланс → `to_thread`.
- 0.3: `_aio_loop`-тред удалён — broadcast через `create_task` в hot_main + двойной
  `sleep(0)` (HTTP-байты уходят в сокет до возврата в candidate loop); `init_broadcast_aio()`
  создаёт aiohttp-сессии в hot_main (попутно закрыт латентный баг: keepalive из hot_main
  пинговал сессии чужого loop'а); мёртвый `_oracle_aio_loop` + `start_oracle_async_workers`
  выпилены; двойной keepalive убран; нативная побудка `wait_for_update_aio` /
  `wait_for_oracle_event_aio` (`call_soon_threadsafe`) вместо `to_thread` на каждый тик.
- Баланс тредов: −3/+1. Тесты: 201 passed (2 failed — pre-existing DRY_RUN на master).

**Коммит `8224133a`** (FEAT-HOTPATH-0.1+1.1, деплой 09:38):
- 0.1: `cache/boundary_stats.py` — счётчики всех потоков §6, лог `[BOUNDARY_STATS]`
  60s (минута + peak/min); sysstat на Ohio включён (поминутно, HISTORY=14).
- 1.1: `apply_update(pos, _stream=..., **fields)` в position_cache — единый сеттер
  всех мутаций ЖИВЫХ Position (8 файлов; payload = готовый снапшот для репликации
  §11.2). Builders до публикации не тронуты (граница для них = `add_position`).
- 1.2: малые кэши уже были функциями — добавлены bump'ы.

**Первая минута данных (стартовый бутстрап, завышенная):**
`requeue_hot=3433 wl_upsert=3054 presign_store=1030 pos_precompute=618
pos_onchain_hf=508 pos_liq_refresh=268 wl_evict=259 notify_update=46 …`
Предварительный вывод по транспорту: даже стартовый пик ~57 msg/s × ~2KB ≈ 100KB/s —
unix socket покрывает с запасом. Подтвердить пиками реального каскада (peak/min
в логе накапливается автоматически).

**Осталось до Этапа 2:** py-spy профиль в волатильность; сутки+ boundary_stats
с каскадным пиком; обкатка 0.3 (fires на едином loop'е); сравнение SENTINEL_LAG
с бейзлайном до 06-12. Затем — проект IPC по фактическим частотам с 4 дополнениями
§11 и сплит (§13 шаг 4). Этап 3 (canary `_call_ms`, возврат `_READ_ROTATE_SLOW_MS`
2500→~600) — после сплита.
