# План фиксов по разбору пролива 2026-09-02 (cbXRP/USDC, Atlas 98.6%)

Источник: `docs/fixes/2026-09-02_PROLIV_CBXRP_REVERTS_ATLAS_DOMINANCE.md`.
Нумерация G1..G7 соответствует находкам №1–№9 сводки §8.

---

## G1 — Preconf-фид: один эндпоинт, длинный таймаут, длинный backoff (находка №1)

**Что в коде.** `services/flashblocks_feed.py` ходит в ОДИН URL
(`config.RPC_FLASHBLOCKS_PRECONF`) одной `requests.Session`:
* `_REQ_TIMEOUT = 4.0` — зависший запрос ослепляет фид на **два блока Base**;
* `_MAX_BACKOFF = 10.0`, первый backoff = 1.0 с — ещё блок слепоты сразу после ошибки;
* каденция idle = 1.0 с, а `_is_armed()` истинно только когда есть presigned/in-flight tx —
  в секунду transmit'а мы почти всегда в IDLE;
* фолбэка нет вообще: `ReadTimeout` = потеря события, а не переключение источника.

**Замер 2026-09-03 (сделан в этой сессии, curl):** pending-вид флешблока отдают ТРИ
бесплатных эндпоинта, а не один —

| url | `eth_getBlockByNumber("pending")` | `eth_getLogs{fromBlock:"pending"}` |
|---|---|---|
| `mainnet-preconf.base.org` | blk 50833502, 66→553 tx внутри блока | 237 логов Transfer @50833518 |
| `mainnet.base.org` | blk 50833503, 106→226 tx | 344 лога @50833518 |
| `base-rpc.publicnode.com` | blk 50833502→503, 655 tx | 1288 логов @50833517 |
| `base.drpc.org` | blk 50833042 — отстаёт на ~460 блоков | — (реплика мёртвая) |
| `1rpc.io/base` | blk 50833041, не двигается | — |

**Фикс.**
1. `RPC_FLASHBLOCKS_PRECONF_URLS` — список источников (дефолт: три живых выше).
2. Ошибка → МГНОВЕННО следующий источник в том же тике, а не сон.
3. `_REQ_TIMEOUT` 4.0 → 1.2 с (`FLASHBLOCKS_REQ_TIMEOUT_SEC`).
4. `_MAX_BACKOFF` 10.0 → 1.0 с, и backoff только когда упали ВСЕ источники.
5. Per-endpoint кулдаун на 429 (короткий), чтобы не добивать лимитированный узел.
6. `_is_armed()` дополнить «в вотчлисте есть позиция у границы» — иначе быстрая
   каденция включается уже после того, как гонка проиграна.
7. Телеметрия по источникам в `get_feed_stats()`.

## G2 — Регресс пути 0.5 → 2.6 с (находка №2)

**Что в коде.** `morpho_gate` уводит confirm в `asyncio.to_thread` (C2). У `to_thread`
исполнитель — ДЕФОЛТНЫЙ executor event loop'а: `min(32, os.cpu_count() + 4)`. На Virginia
(t3.micro, 2 vCPU) это **6 потоков**, а `MORPHO_PARALLEL_CANDIDATES = 8`. Тот же дефолтный
executor делят все прочие `to_thread` горячего пути (`sniper_gates._fetch_applied_price`,
`_fetch_borderline_hf`, `_emergency_liq_refresh`). Каскад кандидатов сериализуется по
6 слотов × (150 мс preconf + 250 мс Alchemy) — это и есть 2.6 с.

**Фикс.**
1. Выделенный `ThreadPoolExecutor` под confirm (`MORPHO_CONFIRM_POOL_WORKERS`, 16),
   `run_in_executor` вместо `to_thread`.
2. Поднять дефолтный executor hot-loop'а (`HOT_LOOP_EXECUTOR_WORKERS`, 32) — это I/O.
3. Circuit-breaker на preconf-звене цепочки confirm: N ошибок за W с → временно
   выкидываем звено (экономит 150 мс × N кандидатов). `preconf_ratio` не трогаем.
4. Замер: реальная длительность confirm в статистике источников.

## G3 — `[LATENCY]` меряет не то, что называет (находка №7)

`sniper_loop:409` ставит `t_wake` один раз на весь тик до обхода `unique_assets`;
`sniper_broadcast:638` передаёт его как `t_price_event = t_hf_detected = t_decision_done`.
Отсюда `queue=2625ms`, `hf=0.0ms`, `decision=0.0ms`.

**Фикс.** Стадийные метки: `t_price_event` (реальный ts pending-цены из `price_cache`),
`t_wake` НА КАЖДЫЙ актив, `t_gate`, `t_confirm_start/done`, `t_calldata`, `t_sign`,
`t_send`. Пишем в лог файра и в `execution_attempts` (`detected_at`/`queued_at`/
`dequeued_at` перестают быть тремя копиями одного числа).

## G4 — Atlas невидим (находки №4, №5)

1. `config.ATLAS_ENTRYPOINT` — арбитрумовский адрес. Base EntryPoint
   `0x583dcfef0d240dc80753f0f0b26513fee27d9b77` в коде отсутствует.
2. `services/morpho_discovery._record_missed_liquidations` не передаёт `is_atlas`
   (колонка есть, всегда 0) и пишет в `competitor` **caller из лога Morpho** — то есть
   солвера внутри Atlas-аукциона, а не роутер транзакции.

**Фикс.** `ATLAS_ENTRYPOINTS` (Arbitrum + Base), `is_atlas_capture` по множеству;
в morpho-дискавери тянуть tx **с дедупом по tx_hash** (Atlas кладёт по 10 ликвидаций в
одну tx → 1 RPC на десяток строк), писать `is_atlas`, `competitor_gas_gwei`,
`competitor` = роутер (`tx.to`), солвера — в новую колонку `solver`.

## G5 — Ставка: переплата впустую и потолок кошелька (находки №3, №6)

Замер пролива: наши 0.2205 gwei → idx 1103; победитель 0.0029 gwei → idx 171.
Порядок на Base — по приходу на секвенсер, ставка позиции не покупает. При этом под
type-2 нода резервирует `gasLimit × maxFeePerGas`, поэтому тот же завышенный tip
**упирает потолок сделки**: tx №3 на $29.68 не подписалась (`insufficient funds`).

**Фикс.**
1. Мягкий абсолютный кап tip'а `GAS_TIP_SOFT_CAP_WEI` (дефолт 0.05 gwei ≈ 17×
   победителя) — снимает переплату, ничего не отнимая у очереди.
2. **Clamp по балансу оператора**: `get_fire_fee_params_wei(..., balance_wei=)` режет
   `maxFeePerGas` до `balance × 0.95 / gas_limit`. Тонкий оператор ОТПРАВИТ дорогой
   шанс по меньшей ставке вместо отказа. Не заменяет пополнение (P0 от 21.08), но
   перестаёт превращать его в блокер.
3. Кэш балансов операторов (сеет часовой чек `sniper_loop`) + выбор лейна, который
   вообще способен подписать шанс.

## G6 — Покрытие вотчлиста (находка №9)

`watchlist=3596 census=66288 adm_queue=52539 lag=3067s cycle≈49m`; 31 из 44 пропусков
второго пролива — `mapped_not_watchlisted`, включая $3 398 и $842.
`_admission_slice` берёт срез строго по возрасту скана — это гарантия покрытия, но не
приоритет: крупная позиция стоит в очереди наравне с пылью.

**Фикс.** Сплит батча: `MORPHO_ADMISSION_SIZE_SHARE` (30%) идёт по известному размеру
долга, остальные 70% — по возрасту (гарантия полного обхода сохраняется). Размер берётся
из результата самого admission-скана (хинт, без единого лишнего RPC).

## G7 — RPC_PROTOCOL_POOL: 470 × 429 в час (находка №8)

🔴 **Не «хронический фон», а баг связности.** Корень не в пуле, а в АТРИБУЦИИ ошибок.

`on_protocol_429(exc)` штрафовал `_providers[_idx]` — «кто сейчас активен», а не «кто
ошибся». При этом confirm-цепочки ОБОИХ гейтов строят фетчеры на СОБСТВЕННЫХ Web3:

* `workers/morpho_gate.py:213` → `MorphoPositionsFetcher(w3, skip_throttle=True)`
* `workers/compound_gate.py:87` → `CompoundPositionsFetcher(w3, skip_throttle=True)`

а `confirm_liquidatable` (`morpho_positions_fetcher.py:875`) и `is_liquidatable_now`
(`compound_positions_fetcher.py:382`) на ошибке зовут **эту же** функцию. То есть каждый
таймаут preconf-узла (188 × 429 + 35 × ReadTimeout за 2 сентября) остужал НЕВИНОВНОГО
провайдера пула на 60 с.

**Воспроизведено локально до фикса** (19 «ошибок» одного чужого эндпоинта):
```
после 21 отказа ОДНОГО preconf-узла: в кулдауне 19/19
  publicnode   total_requests=0 total_errors=2 cooldown=60.0s
  Tenderly     total_requests=0 total_errors=2 cooldown=60.0s
→ get_protocol_w3() из admission-скана занял 30.0s
```
`total_requests=0` — провайдеры не сделали ни одного запроса. Это и есть «в момент
файра все 19 провайдеров ушли в кулдаун за одну секунду» (§3.4), а 30-секундные сны
внутри admission-скана — вклад в `adm_lag=3067s` / `cycle≈49m` (находка №9).

Три сопутствующих дефекта, найденных там же:
1. `-32016 «over rate limit»` — ровно тот ответ, которым свободный узел отвечает под
   нагрузкой (замер 01.09, записан в `config.py`), — **не входил в `should_rotate`**:
   настоящий rate-limit провайдера пула ротацию не вызывал. Как и `-32005`
   (месячная квота): он есть в `_QUOTA_MARKERS`, но тот список проверяется ПОСЛЕ
   `should_rotate` и до него не доходил.
2. `get_protocol_w3()` всегда искал от индекса 0 — весь бюджет 3 req/s круглосуточно
   бил в одного free-провайдера.
3. Кулдаун плоский 60 с → ровный цикл «отказ → 60 с → отказ».

**Фикс.** `on_protocol_429(exc, w3=None)`: штраф тому клиенту, на котором упало; клиент
не из пула — пул не трогаем вообще. Все 12 вызывающих мест передают свой w3.
`-32016`/`-32005`/`over rate limit` добавлены в `should_rotate`. Round-robin по первым
`PROTOCOL_POOL_SPREAD_N`=4 живым (3 req/s → 0.75 на провайдера). Экспоненциальный
кулдаун 60→120→240… до 600 с, затухание по окну `PROTOCOL_POOL_ERROR_WINDOW_SEC`
(🔴 именно по окну, а не по `mark_ok`: `mark_protocol_ok()` в этом пуле не вызывает
НИКТО, счётчик рос бы монотонно). Сон при полностью остывшем пуле 30 → 5 с.
Телеметрия `get_pool_health()` / `top_offenders()` в heartbeat.

⚠️ **Та же схема атрибуции по `_idx` остаётся в `rpc_cold_pool` и `rpc_logs_pool`** —
там нет чужих репортёров (все вызывающие берут w3 из своего пула), поэтому осталась
только межпоточная гонка внутри пула, а не кросс-пуловое отравление. Не трогали.

---

# Что реализовано (2026-09-03)

Тесты: **712 passed, 2 failed** — оба провала базовые и известные
(`test_sniper_gates.py::TestHappyPath` ×2, см. `reference_v3_local_venv`). Новых
регрессий нет. Новый файл: `tests/test_proliv_2026_09_02_fixes.py` (36 тестов).

| # | файл | суть |
|---|---|---|
| G1 | `config.py`, `services/flashblocks_feed.py` | `RPC_FLASHBLOCKS_PRECONF_URLS` (3 замеренных источника), фейловер В ТОМ ЖЕ ТИКЕ, таймаут 4.0→1.2 с, backoff 10→1 с, бюджет всего полла 2 с, кулдаун ПО ИСТОЧНИКУ, быстрая каденция при позиции у границы, `get_endpoint_stats()` |
| G2 | `config.py`, `workers/morpho_gate.py`, `workers/sniper_loop.py` | выделенный `ThreadPoolExecutor(16)` под confirm вместо дефолтного (6 на 2 vCPU), дефолтный executor hot-loop поднят до 32, circuit-breaker на preconf-звено |
| G3 | `cache/price_cache.py`, `workers/sniper_broadcast.py`, `workers/morpho_gate.py`, `workers/sniper_loop.py` | `get_oracle_pending_at()`, сквозные стадии `feed/wake/gate/confirm/calldata/sign/bcast` в логе файра, три РАЗНЫЕ метки в `execution_attempts`, `t_wake` на каждый актив |
| G4 | `config.py`, `analysis/liquidation_call_monitor.py`, `services/morpho_discovery.py`, `db/schema.sql`, `db/database.py` | `ATLAS_ENTRYPOINTS` (Base `0x583dcfef…` + Arbitrum), `is_atlas`/`competitor_gas_gwei` пишутся, `competitor` = роутер, новая колонка `solver`, миграция v1, дедуп `eth_getTransactionByHash` по tx |
| G5 | `config.py`, `cache/gas_cache.py`, `cache/operator_pool.py`, `workers/morpho_gate.py`, `workers/sniper_loop.py` | мягкий кап tip'а 0.05 gwei, `clamp_fee_to_balance()`, кэш балансов операторов, первый чек через 20 с после старта вместо часа |
| G6 | `config.py`, `workers/morpho_scan_worker.py` | 30% admission-батча по размеру долга, хинт из самого скана (0 доп. RPC), честная оценка `adm_cycle` |
| G7 | `config.py`, `services/rpc_protocol_pool.py`, `services/morpho_positions_fetcher.py`, `services/compound_positions_fetcher.py`, `services/morpho_discovery.py`, `workers/morpho_scan_worker.py`, `workers/compound_scan_worker.py` | атрибуция ошибки виновному клиенту (чужой клиент → пул не трогаем), `-32016`/`-32005` в `should_rotate`, round-robin по 4 живым, экспоненциальный кулдаун с затуханием по окну, сон при пустом пуле 30→5 с, `get_pool_health()`/`top_offenders()` |

## Живая проверка G1 (2026-09-03)

```
sources: [mainnet-preconf.base.org, mainnet.base.org, base-rpc.publicnode.com]
poll 0: blk=50834181 txs=151  294ms
poll 1: blk=50834181 txs=283  178ms      ← pending растёт внутри блока
poll 2: blk=50834182 txs=311  734ms
с мёртвым preconf: blk=50834182 txs=508  294ms
endpoint stats: mainnet-preconf ok=3 err=1 cooldown=4.7s | mainnet.base.org ok=1 err=0
```
Симуляция ReadTimeout на головном узле стоит **294 мс и одного переключения**, а не события.

## 🔴 Побочный эффект G5, который надо понимать

Мягкий кап делает резерв одной транзакции ФИКСИРОВАННЫМ:
`baseFee×3 + 0.05 gwei ≈ 0.065 gwei × 1.4M ≈ 0.000091 ETH`.
Кошелёк с 0.0004 ETH теперь подписывает **любой** приз — включая те $29.68 и $2 362,
которые он отклонял. `max_signable_profit_usd` возвращает `inf`, в `[OPERATORS]`
печатается `≤$∞`.

Это НЕ отменяет пункт P0 «пополнить операторов» от 21.08: 0.0004 ETH — это ~4 файра
по газу, дальше кошелёк пуст. Но перестало быть блокером на КАЖДОЙ дорогой сделке.

## Не сделано / открыто

* **Деплой на Virginia** — код только локально, сервер на прежней версии.
* **Миграция БД v1** применяется автоматически при старте (`init_db → _migrate`);
  на живой Postgres проверить строку `[DB] migration 1 applied` в логе.
* **Бэкфилл `is_atlas`/`solver` по истории** `missed_liquidations` не делался —
  новые строки пишутся правильно, старые остаются с солвером в `competitor`.
* Кап tip'а 0.05 gwei — гипотеза на ТРЁХ ончейн-точках одного блока. Если после
  первых успешных файров окажется, что позиция всё же покупается ставкой,
  поднимается одной env: `GAS_TIP_SOFT_CAP_GWEI`.
