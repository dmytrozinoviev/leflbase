# Ревью v1 · 04 · Архитектура ядра

Срез ревью 08.12.2026: `main.py`, `config.py`, `core/`, `cache/`, `db/`, `services/`, `tg/`, `queues/`, `analysis/`, `tests/`.
Пути — относительно `archive/liquidation_engine_base/`.

## 0. Метрики

| модуль | файлов | строк |
|---|---|---|
| main.py / config.py | 2 | 1155 / 4876 |
| workers/ | 49 | 38 308 |
| services/ | 61 | 19 253 |
| analysis/ | 30 | 5 820 |
| cache/ | 31 | 5 122 |
| tg/ | 7 | 4 782 (`bot.py` 3346) |
| core/ | 19 | 3 369 |
| db/ | 2 | 2740 + схема 517 |
| queues/ | 2 | 276 |
| tests/ | 242 | 40 369 (2435 тестов) |
| scripts/ | 168 | 23 492 |

Рабочий код без тестов и скриптов ≈86k строк. Связность (AST): 1336 импортов верхнего уровня, **1217 ленивых** (внутри
функций). Входящие: `cache.price_cache` 57, `core.kill_switch` 55, `db.database` 35, `tg.notifier` 30,
`cache.watchlist_cache` 30 (Aave), `queues.positions_queue` 22. Исходящие: `main` 84, `tg.bot` 50, `sniper_loop` 39,
`decision_worker` 34, `receipt_collector` 29. **14 нарушений слоя** (services → workers: `receipt_collector →
morpho_gate/morpho_scan_worker/price_worker`, `flashblocks_feed → svr_shot/v6_batch/moonwell_worker/svr_apply_scheduler`,
`denim_feed → v6_batch/moonwell_worker`, `morpho_positions_fetcher → svr_shot`).

## 1. Поток данных (Morpho)

```
СОБЫТИЯ
 ├ AnswerUpdated: price_worker (WS + HTTP latestRoundData) · sniper_oracle (WS + getLogs 250 мс) · oracle_tx_worker ·
 │   flashblocks_feed (getLogs "pending") · denim_feed (WS newHeads+logs по полосам → обработчики flashblocks_feed._handle_*)
 ├ ликвидации конкурентов, metacall/разлок, наши tx → те же обработчики
 ├ Binance (cex_price_worker), Uniswap Swap WS, DEX-пулы (dex_liquidity_worker, v5_pool_state)
 ▼
cache/price_cache (lock, roundId, ws_lead) → core/event_bus.publish(PRICE_UPDATE)

ПОЗИЦИИ: morpho_discovery (Borrow getLogs → DB) + morpho_census_api (раз в сутки) + morpho_ws_discovery + backfill + seed
 → morpho_scan_worker (HOT 30 с / WARM 70 с / OBS) → morpho_positions_fetcher (multicall3, accrue, liq_price)
 → cache/morpho_record_cache + morpho_watchlist + morpho_oracle_cache

HF/РЕШЕНИЕ: morpho_hf_worker (PRICE_UPDATE → compute_live_hf_morpho) → sniper_loop (гейты sniper_gates, safety_floor,
 price_sanity, circuit_breaker, kill_switch) → adapters/registry → MorphoAdapter → morpho_gate.try_execute_morpho
 (confirm-пул, plan_liquidation, build_liquidation). Параллельно: svr_shot, v6_batch, vt2_transmit/mw_vt/mw_cash_vt,
 moonwell_worker→moonwell_shot

ОТПРАВКА: подпись eth_account (coincurve) в ~13 местах; nonce: execution_state, operator_pool, свои счётчики в
 v6_batch/vt*/validity_tx → sniper_broadcast (aiohttp-гонка) | seq_sender | validity_tx | raw_rpc_sender

КВИТАНЦИИ: receipt_collector (2158 строк): квитанция, классификация реверта, реплей, конкурент, cooldown, ресинк nonce →
 db; sniper_broadcast пишет execution_attempts; v6/vt2 → batch_results; tg/notifier, tg/bot (~96 функций)
```

Moonwell: `services/moonwell_book.py` (книга, целочисленная модель Comptroller), `services/moonwell_feeds.py` →
`moonwell_worker` → `moonwell_shot` / `mw_vt` / `mw_cash_vt`.

## 2. Конкурентность и состояние

- `main.start_workers` (main.py:721): 23 базовых потока + 26 Aave (если включён) + 7 Compound + 7–8 Morpho; ещё 52 места с
  `threading.Thread(` — в бою **60–90 потоков**.
- Несколько event loop: `sniper_loop` (`asyncio.run(hot_main())`, main.py:1501), price_worker, uniswap_ws_worker,
  borrow_scanner, morpho_ws_discovery, debt_burn_scanner, cex_price_worker; мосты `run_coroutine_threadsafe`.
- Шапка `sniper_loop.py:4` «один OS-тред, нет GIL» неверна → костыли: `sys.setswitchinterval`, seq_sender «мимо loop»,
  hot_prep/HY-окна, LOOP_STALL, mallopt/malloc_trim, ручной gc-демон.
- Очереди: `core/event_bus.py` (25 строк) — глобальный dict неограниченных `queue.Queue`; ещё positions/borrowers (Aave),
  forensics, gate_skip, `body_q`.
- Состояние — 31 модуль `cache/`, глобальные dict, **181 Lock/RLock**.
- Postgres: psycopg2 `ThreadedConnectionPool(2,32)` с обёрткой под sqlite (`?`); синхронно; на старте читаются census,
  `vt_day_restore`, `restore_asset_pool_state`, revert_cooldowns.

**Лишнее на горячем пути:** синхронный `db.insert_execution_attempt` в `_fire_async` (`sniper_broadcast.py:928`, 1159, 1408);
3–4 источника одного AnswerUpdated с дедупом в price_cache (гонки FIX-ROUND-NS/FIX-STALE-RPC, :40–60); рассылка
PRICE_UPDATE в аналитику (radar, fragility, gmx_signal); ленивые импорты в горячих функциях; логирование строками.

## 3. config.py

4876 строк, 2743 — комментарии; ~1123 имён, **832 ENV** (+5 в обход config). Префиксы: V6 172, MOONWELL 148, MORPHO 121,
SVR 67, RPC 55, MW 51, FLASHBLOCKS 22, VT2G 17, DENIM 17, VT2 16, BROADCAST 14. Внутри — таблицы токенов/фидов/пулов
(1994–2960) и бизнес-логика (`swap_route_candidates`, `estimate_slippage_rate`, `estimate_gas_used`,
`route_liquidity_usd`, `moonwell_mode`, `morpho_v5_active`, :2650–2955, 4512), карантин RPC при импорте (`_rpc_env` :95).

Неиспользуемых имён 35; мёртвых по смыслу 35–45%: Aave/Compound (`SUPPORTED_PROTOCOLS = ["morpho"]` с 12.08, :611);
Stage 5/6A/9/13/14/18A/19; `GMX_PYTH_SIGNAL_ENABLED=True` с ассетами Arbitrum (:4325); Timeboost/Kairos; PRE_EVENT, UOE;
22 FLASHBLOCKS_* (по умолчанию "1", doorbell на мёртвый `mainnet.flashblocks.base.org`, :925).

Запутанное: `MORPHO_V5_LEG_GAS_RACE` (:1346); блок Moonwell-выстрела (:4512–4560); V6_VT_* (:3556–3608) — шесть
параметров на одну ставку; `moonwell_mode()` молча `live → shadow`; пары «до/после Denim».

## 4. БД (`db/schema.sql`, 26 таблиц)

Нужно: `protocol_borrowers`; `executions` + `execution_attempts` (свести в одну); `batch_results`; `revert_cooldowns`,
`scanner_state`, `kill_switch_log`, `schema_migrations`. Телеметрия (в events/JSONL): `pipeline_latency`,
`rpc_performance_stats`, `sequencer_metrics`, `worker_health`, `decision_misses`, `liq_gate_skips`, `missed_liquidations`,
`svr_events`, `orderflow_signals`, `oracle_dex_gaps`, `cascade_events`, `price_updates`, `strategy_stats`, `opportunities`.
Наследие Aave: `borrowers`, `positions`. `watchlist_live`/`snapshot_meta` — для дашборда. `database.py` — 120 функций,
миграции ALTER-блоками в `init_db`.

## 5. services/

**Переносить:** `base_time.py` (220); `validity_tx.py` (261); `seq_sender.py` (250, идея — в async); `denim_feed.py` (958 →
≈300, зависит от flashblocks_feed); `moonwell_book.py` (436), `moonwell_feeds.py` (231); `chainlink_aggregators.py` (306);
`morpho_positions_fetcher.py` (1462: `accrue_borrow_assets` :157, `_bonus_from_lltv` :283, `compute_live_hf_morpho` :416,
`confirm_liquidatable` :1275); `morpho_discovery.py`, `morpho_census_api.py`; `calldata_codec.py` (67); `web3_factory.py`
(урок: внутренние повторы web3 7.x ≥1.9 с); `rpc_tiers.py`, `rpc_budget.py` (правило, не код).

**Свести в один:** `rpc_cold_pool`, `rpc_protocol_pool` («двойник» ради изоляции Aave/Compound), `rpc_logs_pool`,
`ws_endpoint_pool`, `chainstack_failover`, `rpc_health`, `web3_chainid_cache`. Ankr ещё в списках — убрать.

**Мёртвое:** `flashblocks_feed.py` — нужны только `_handle_answer_updated` :616, `_handle_liquidation` :725,
`_handle_secondary_round` :741, `decode_transmit` :1348, реестр pending и учёт metacall; ~1200 строк мёртвые, потоки
стартуют безусловно (main.py:735–737). `raw_rpc_sender.py`; aave_*, borrow_scanner, bootstrap_borrowers, subgraph_sync,
debt_burn_scanner; compound_*; заглушки fast_arb/lst_arb/svr_auction_monitor/fastpath; телеметрия liq_attribution,
latency_tracker, cache_integrity_checker, watchlist_snapshot_publisher, hot_prep. `receipt_collector.py` — делить на
квитанции, классификатор, nonce.

## 6. Ценные куски

| что | где | качество |
|---|---|---|
| HF/ликвидность Moonwell (копия Comptroller) | `analysis/moonwell_hf.py` (201) | **высокое** |
| inv LIF Morpho | `core/adapters/morpho_adapter.py:60` | высокое |
| accrue, метрики, live HF Morpho | `services/morpho_positions_fetcher.py:157, 364, 416` | хорошее, вынуть из класса |
| роутер сплита UniV3/Aero | `core/adapters/morpho_v5_router.py` (515) | хорошее, убрать глобалы |
| calldata Morpho v4/v5 | `morpho_adapter.build_liquidation/_encode_v5` (:577, :646) | среднее |
| время блока | `services/base_time.py` | высокое |
| validity tx | `services/validity_tx.py` | высокое, уникальное |
| proxy→aggregator, decode transmit | `chainlink_aggregators.py`, `flashblocks_feed.decode_transmit:1348` | хорошее |
| checksum-кэш | `core/fast_checksum.py` | хорошее |
| подпись coincurve | проверка в main.py:~850, сама — в 13 файлах | нужен единый `signer` |
| nonce | `cache/operator_pool.py`, `cache/execution_state.py` + 5 мест | **низкое** — 37 функций в 14 файлах |
| газ | `cache/gas_cache.py`, `config.estimate_gas_used` :2858, v5_router, `V6_GAS_LIMIT_SCALE` | раздроблено |
| kill switch, гейты | `core/kill_switch.py`, `core/gates/*` | среднее, как инварианты |
| порядок roundId, защита от отставшей реплики | `cache/price_cache.py:40–60` | урок |

## 7. Проблемы

1. Божественные модули: `config.py`, `tg/bot.py`, `receipt_collector.py`, `flashblocks_feed.py`, `database.py`,
   `v6_batch.py`, `svr_shot.py`, `sniper_gates.py`.
2. Наследие отключено флагами, а не удалено: ~30 Aave-воркеров (main.py:752); безусловно стартуют radar, pressure,
   adaptive_trigger, cex_price, uniswap_ws, dex_liquidity, svr_apply и три flashblocks-потока (main.py:723–745);
   DORMANT `unified_opportunity_engine` (ссылка из tg/bot); Arbitrum-пути в `core/execution_paths.py`; заглушки в analysis;
   никем не импортируемые модули. 35–40% строк — выключенное.
3. Флаги-призраки: off/shadow/live и до/после Denim; FLASHBLOCKS_* включены; объявленные и не читаемые; GMX_PYTH.
   В тестах 1236 `setattr(config, …)` в 151 файле.
4. Дублирование: 3 RPC-пула + WSS; 3–4 источника AnswerUpdated; 2–3 пути отправки; подпись в 13 местах, nonce в 14.
5. Связность: 1217 ленивых импортов, 14 обратных зависимостей, шины фактически нет.
6. Конкурентность: потоки + несколько loop + GIL, 181 Lock, синхронный psycopg2 в выстреле.
7. Тесты: 197 из 242 файлов — регрессии к датам; один `network`-тест; мокают внутренности (`conftest.py` выставляет ENV
   вроде `V6_GAS_LIMIT_SCALE=1.0`). Хорошо покрыты: calldata Morpho, книга и HF Moonwell, base_time, nonce полос,
   гейты, validity (V6/VT2/MVT), denim_feed, классификатор квитанций — это и есть набор «золотых векторов» для v2.

## Рекомендация

Один процесс, один asyncio loop (подпись и тяжёлый расчёт — в executor/процесс). Один источник событий (WS
newHeads+logs + дочитка). Книги Morpho/Moonwell в памяти с чистыми функциями HF. Единые `RpcPool`, `Signer`,
`NonceManager` на полосу, `Gas`, `Sender` (секвенсер + validity). Квитанции — отдельная задача, запись асинхронно.
Конфиг pydantic, 60–100 параметров, протоколы и пути — данными. Хранилище: 5–6 таблиц или JSONL.
