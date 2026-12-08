# liquidation_engine_base — полный пайплайн по фактическому коду

**Дата аудита:** 2026-08-14
**Обновлён:** 2026-08-14 (второй проход по коду после фиксов B1–B4 / C1–C2 / D1–D4, коммит `81532ed3`). Все места, изменённые фиксами, перечитаны заново; вердикт готовности и оставшиеся блокеры — в `docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md`, финальный блок.
**Метод:** прямое чтение кода (main.py, config.py, workers/, services/, core/, queues/, db/, contracts/), не документация и не память — там, где память/старые доки расходятся с кодом, это явно помечено ниже (§10).
**Область:** `SUPPORTED_PROTOCOLS = ["morpho"]` (`config.py:209`) — Aave и Compound код присутствует в репозитории (форк v3), но выключен на старте. Документ описывает живой Morpho-путь и указывает, где инфраструктура общая (shared) с выключенными протоколами.

---

## 0. Топология на одну картинку

```
[Base RPC: логи + poll]                     [Chainlink WS/HTTP + CEX + DEX-spot]
        │                                              │
        ▼                                              ▼
 ДИСКАВЕРИ (4 слоя, §1)                        ЦЕНЫ / ОРАКУЛЫ (§3)
 discovery / census_api / ws / backfill                │
        │  пишут → protocol_borrowers (PG)     price_cache / oracle_price_cache
        │  + _market_borrowers (in-mem)                │  ├─ notify_update() → wake sniper_loop
        ▼                                              │  └─ event_bus PRICE_UPDATE → morpho_hf_worker
 morpho_scan_worker: admission + tier-refresh ◄─────────┘
 (HOT/MAINTAINED/OBSERVATION + near-liq + emergency, §2)
        │  пишет Position(protocol="morpho")
        ▼
 morpho_watchlist / morpho_record_cache / morpho_asset_index / morpho_oracle_cache (изолированные кэши)
        │
        ▼
 sniper_loop (§4) ── per-asset кандидаты → adapters.get_adapter_for(pos)
        │
        ▼
 morpho_gate.try_execute_morpho (§4.2) — триггер → SafetyGateFloor → swap-route → profit → on-chain confirm
        │  DRY_RUN? печать и стоп : дальше
        ▼
 sniper_broadcast._fire_async_coro (§5) — sign → мультипуть broadcast (до 20 RPC, 2 tier)
        │
        ▼
 receipt_collector (§5) — wait_for_transaction_receipt → success/revert-классификация → DB/telemetry
        │
        ▼
 kill_switch (§6) — считает tech-реверты и daily loss, может поставить soft-pause
```

Параллельно: `worker_supervisor` (main.py:628) держит whitelist критичных воркеров живыми; `tg/bot.py` + `tg/notifier.py` — телеметрия/управление; Postgres — единственный источник правды между рестартами.

---

## 1. Discovery / census — как борровер попадает в систему

Четыре слоя, все сходятся в один writer-путь `_filter_and_upsert` (`services/morpho_discovery.py:171`), который пишет в Postgres `protocol_borrowers(protocol='morpho')` и в in-memory scoping map `_market_borrowers: dict[str, set]`.

1. **`morpho_discovery_worker`** (`services/morpho_discovery.py:256`) — АВТОРИТЕТНЫЙ слой. Poll `eth_getLogs` на `Borrow`/`Repay`/`Liquidate` (топики `:60-68`), окно `_CHUNK_BLOCKS=2000`, каждые `MORPHO_EVENT_POLL_SEC`≈30s, при старте lookback `_INITIAL_LOOKBACK=1800` блоков (~1ч). "Авторитетность" — не сам ивент, а то, что перед upsert/evict код перечитывает on-chain `position(id,borrower).borrowShares`: закрытые (`==0`) выселяются (`_evict_closed`, :224-253). Новый `marketId` из Borrow резолвится через `idToMarketParams` и регистрируется только если коллатераль ∈ `config.COLLATERAL_WHITELIST` (`_resolve_and_register_markets`, :129-168). После upsert — fast-track в `morpho_scan_worker.enqueue_priority_admit(...)` (:199-200, lazy import против цикла).
2. **`morpho_census_api_worker`** (`services/morpho_census_api.py:390`) — полный снимок раз в `MORPHO_CENSUS_INTERVAL_SEC`=24ч через `blue-api.morpho.org` GraphQL. Обход блю-апишного лимита `skip<=10000`: если у рынка `countTotal>9500` (`_BISECT_SAFE_MAX`, :103) — рекурсивная бисекция диапазона `borrowShares` (`_fetch_market_bisect`, :189, глубина до 60) вместо плоской пагинации. Найдено на проде: один рынок (`0x9103c3b4…`) — 35 281 позиция, что и вызвало лимит. Пишет DB + прогоняет через `ingest_census_markets` (тот же авторитетный путь), плюс "zombie prune" — `mark_protocol_borrower_inactive` для адресов, отсутствующих в свежем ответе API (только если снятых >100, защита от частичного ответа).
3. **`morpho_ws_discovery_worker`** (`services/morpho_ws_discovery.py:113`) — реалтайм push, `eth_subscribe("logs", topics=[Borrow])` **только Borrow**, evict остаётся HTTP-poller-эксклюзивом. Буфер флашится по `_FLUSH_AT=20` адресов или `_FLUSH_SEC=10.0`. Гейтится наличием `WS_ORACLE` + `MORPHO_WS_DISCOVERY_ENABLED`.
4. **`morpho_deep_backfill_worker`** (`services/morpho_discovery.py:371`) — одноразовый full-history скан от `MORPHO_DEPLOY_BLOCK` до head на low-priority RPC-слоте, чекпоинт в `scanner_state`. Самоотключается, если census уже ≥500 (`MORPHO_DEEP_BACKFILL_MIN_CENSUS`).

**Warm-start seed** (перед всеми четырьмя, синхронно на старте, `main.py:884-885`): `services/morpho_seed.py::seed_from_v2_db` — разовый импорт census из v2 SQLite (`MORPHO_V2_SEED_DB`), 4 кандидатных SELECT, первый непустой побеждает, флаг "выполнено" в `scanner_state`.

**Очередь:** `queues/borrowers_queue.py` (HOT/WARM/COLD) в discovery Morpho **не участвует вообще** — это Aave/Compound-путь. У Morpho своя изолированная приоритезация внутри `morpho_scan_worker.py`: `enqueue_priority_admit`/`_drain_priority` (голый `set`, HOT fast-track) + `_admission_slice` (ротация по scoping map для ещё не в watchlist).

**Таблица Postgres:** `protocol_borrowers` (`db/schema.sql:45-57`) — `(address, protocol)` PK, `first_seen/last_seen`, `last_hf`, `debt_usd`, `coll_usd`, `is_active`. Census 61 782 борровера на 2026-08-12 (память, актуально проверять `/api` или `select count(*)`).

---

## 2. Позиции + Health Factor + тир-рефреш

### 2.1 Расчёт HF (`services/morpho_positions_fetcher.py`)

Один Multicall3 `aggregate3` на все зарегистрированные рынки: `market(bytes32)` + `oracle.price()` (`_read_market_states`, :315), затем батчи `position(bytes32,address)` по 50 адресов/колл (`_batch_positions`, :364, `_POS_ADDR_PER_BATCH=50`).

Чистая арифметика в `compute_position_metrics` (:205, юнит-протестирована):
```
borrow_raw     = borrowShares × totalBorrowAssets // totalBorrowShares      (:230, курс шар→активы)
coll_value_raw = collateral × oracle_price // 1e36                          (:234, ORACLE_PRICE_SCALE=1e36)
HF             = (coll_value_raw × lltv) / borrow_raw                       (:236, lltv = lltv_wad/1e18)
liq_price      = collateral_price_usd / HF                                  (:242)
```
Это **изолированный per-market** HF — не агрегированный, как у Aave (там один `HF` на все позиции кошелька через `AaveOracle`). У Morpho каждый рынок (пара coll/loan + свой LLTV + свой oracle) считается независимо; `fetch_multi_user_positions` (:480) берёт худшую (мин. HF, затем макс. debt) запись по борроверу.

Бонус ликвидации выводится из LLTV, не хардкожен: `LIF = min(1.15, 1/(0.3·lltv + 0.7))` (`_bonus_from_lltv`, :127) — при lltv=0.86 → бонус **4.38%** (не 13.1%, как было написано здесь до 2026-08-14 — формула верна, пример был неверен; на 0.915 → 2.62%, на 0.945 → 1.68%). Это же 1/LIF — множитель, по которому Morpho считает `repaidAssets` из `seizedAssets`; целочисленный близнец формулы — `core/adapters/morpho_adapter.inv_lif_wad`.

`confirm_liquidatable` (:586) — единственная авторитетная проверка перед файром (у Morpho Blue нет view `isLiquidatable()`): свежий `market()+oracle.price()+position()` в одном multicall, fail-closed на любую ошибку RPC/декода.

`compute_live_hf_morpho` (:257) — дешёвый **in-memory** HF-прокси (USD-базис, без RPC), используется только чтобы решить, КОГДА будить воркер — не авторитетен для файра.

### 2.2 Тир-рефреш лестница (`workers/morpho_scan_worker.py`, тик `_LOOP_SEC=5.0s`, кэп `_REFRESH_CAP=400`/тик, HOT-first)

| Тир | Условие HF | Интервал | Константа |
|---|---|---|---|
| HOT | `< 1.02` | 30s | `MORPHO_REFRESH_HOT_SEC` |
| MAINTAINED | `1.02–1.10` | 70s | `MORPHO_REFRESH_WARM_SEC` |
| OBSERVATION | `≥ 1.10` / неизвестен | 1800s | `MORPHO_REFRESH_OBS_SEC` |
| near-liq accel | `0 < HF < 1.005` | 5s (перебивает тир) | `MORPHO_NEAR_HF` / `MORPHO_NEAR_REFRESH_SEC` |
| emergency | `age ≥ 300s` | форс-рефреш | `MORPHO_EMERGENCY_AGE_SEC` |
| admission | 300 борроверов/тик, ротация по "замаплено, но не в watchlist" | — | `MORPHO_ADMISSION_BATCH` |

⚠️ **Таблица выше — расписание, а не факт.** Замер C4 (косвенный, по логам сервера 2026-08-14): фактический цикл `morpho_refresh_worker` **≈16–20s**, `refreshed` упирается в кап 400 почти каждый цикл. То есть тир near-liq (5s) не соблюдается вообще, HOT (30s) — на грани, а очередь due копится. Каденцию у линии реально держит только `morpho_attack_refresh` (`skip_throttle=True`, кэп 60 позиций). Heartbeat `[MORPHO_REFRESH]` теперь печатает `loop=X.Xs (max …; prio/due/adm) | rpc=N in 50s, throttle_wait=W.Ws` — прямой замер после деплоя решает, упор в наш `PROTOCOL_POOL_RPS` или в CPU (C3).

`workers/morpho_attack_refresh.py::morpho_attack_refresh_worker` — keep-alive для near-liq окна `MORPHO_ATTACK_WINDOW=1.10`, свип каждые `MORPHO_ATTACK_REFRESH_SEC=8.0s` (совпадает с "~8s freshness" из комментария main.py:901), кэп 60 худших-HF борроверов (`MORPHO_ATTACK_CAP`). Работает на **отдельном keep-alive RPC** (`get_attack_w3(skip_throttle=True)`) — не делит бюджет с census/admission, чтобы их throttling не мог его заголодать.

`workers/morpho_hf_worker.py::morpho_hf_worker` — "гибрид §3.3": подписывается на `event_bus.PRICE_UPDATE` (:67), при тике цены смотрит `morpho_asset_index.borrowers_for(asset)` (учитывает, что позиция Morpho чувствительна и к collateral, и к loan-токену — двусторонний индекс), пересчитывает `compute_live_hf_morpho` **без RPC**, и если `< MORPHO_WAKE_HF=1.005` — будит sniper через `notify_update`. Только эвристика пробуждения, не подтверждение.

### 2.3 Где живёт состояние (изолировано от Aave — "Option B")

- `cache/morpho_watchlist.py` — `{collateral_symbol → {borrower → Position(protocol="morpho")}}`
- `cache/morpho_record_cache.py` — `{borrower → raw fetcher record}` (market_params, collateral_raw, borrow_shares, oracle_price — то, что не влезает в общий `Position.__slots__`)
- `cache/morpho_asset_index.py` — обратный индекс `{asset → {borrower}}` для двусторонней чувствительности HF
- `cache/morpho_oracle_cache.py` — `{market_id → (oracle_price_raw, sampled_at)}`, макс. возраст `MORPHO_ORACLE_PRICE_MAX_AGE_SEC=90s`

Каждый `_publish` (`morpho_scan_worker.py:158`) заранее считает calldata (`record["pre_calldata"]`). ⚠️ С фикса B2 (2026-08-14) это **резервный** путь: если on-chain confirm вернул свежее состояние, гейт пересобирает calldata на нём, и предрасчёт используется только когда confirm выключен/не отдал state.

⚠️ **Проверено по коду 2026-08-14: при `MORPHO_ONCHAIN_CONFIRM=True` этот фолбэк недостижим.** `confirm_liquidatable` отдаёт `state` всегда, когда вердикт `True`; все ветки без `state` возвращают `False`/`None`, а на них гейт выходит раньше. То есть `pre_calldata` считается для каждой из ≤400 позиций каждого цикла (а это `plan_liquidation` → скоринг маршрутов → `select_best_route` → ABI-энкод) и **не используется никогда**. На CPU-throttled инстансе (C3) это прямой вклад в 16–20-секундный цикл. Убирать нельзя вслепую: тот же `record["pre_calldata"]` — единственный путь при выключенном confirm.

### 2.4 Адаптер (`core/adapters/morpho_adapter.py`)

Три функции адаптера, которые стоит знать поимённо (все — чистая арифметика, без RPC):

- **`inv_lif_wad(lltv_wad)`** — целочисленная копия Morpho's `liquidationIncentiveFactor`, инвертированная: `1/LIF = 0.7 + 0.3·lltv`, с полом `1/1.15` от кэпа LIF. Это тот самый множитель, по которому Morpho считает `repaidAssets` из `seizedAssets`. До 2026-08-14 билдер умножал на `lltv` вместо этого — блокер B1, реверт на каждом файре.
- **`plan_liquidation(record, fresh=None)`** — ЕДИНСТВЕННЫЙ источник размера: выбор venue по деньгам (`config.swap_route_candidates`, скоринг `notional × [(1−fee)(1−slippage) − 1/LIF]`, tie-break <2% в пользу более дешёвого/короткого маршрута) → кап `seized` по `MORPHO_MAX_POOL_IMPACT_PCT` глубины маршрута → кламп §3.7 (`repaid ≤ borrow_raw × 0.999`) → `flash = repaid × (1 + MORPHO_FLASH_BUFFER_BPS/1e4)`. Прямая формула `repaid` округляет **вверх** (Morpho считает `wDivUp`), обратная — вниз. `fresh` подставляет состояние из on-chain confirm.
- **`estimate_net_profit_usd(record, plan=None)`** — net по ТОМУ размеру, который уйдёт в файр: `seized_usd×(1−swap_fee)×(1−slippage) − repaid_usd − premium − gas`. Это ровно то, что связывает `amountOutMinimum` контракта. Буфер флеша не вычитается: v4 больше не берёт своп за неизрасходованную часть. Возвращает `0.0` на любой несайзабельной/неоценимой позиции → гейт блокирует файр (в т.ч. когда неизвестна цена loan-токена — кап по глубине в этом случае не ставится, но и файра не происходит).

Реализует интерфейс `core/adapters/base.py` (discovery / fetch_positions+compute_hf+liq_trigger_price / try_execute / build_calldata) + миксин `SafetyGateProvider` (confirmed_price, price_is_fresh, position_fresh, engine_warm) + собственный `has_swap_route` (Morpho-коллатераль часто экзотика — PT/GLV/RWA без Uniswap-маршрута, нужен явный whitelist). `oracle_gate_kind = "morpho_market_oracle"` (:55) против Aave `"aave_svr_apply"` — отражает, что у Morpho каждый рынок подтверждается своим `oracle.price()`, а не общим AaveOracle.

---

## 3. Цены и оракулы

### 3.1 Источники и покрытие

| Источник | Файл | Актив(ы) | Роль |
|---|---|---|---|
| Chainlink WS push | `price_worker.py:828 _ws_price_worker` | все `CHAINLINK_FEEDS` (WETH, cbETH, wstETH, weETH, cbBTC, ezETH, wrsETH, LBTC, EURC, AAVE, tBTC, syrupUSDC) | `AnswerUpdated` на самом aggregator (не proxy), ~50ms |
| Chainlink HTTP poll | `price_worker.py:925 _http_price_worker` | те же | adaptive: 300s если WS жив (<30s), иначе 30s |
| On-chain LST ratio | `price_worker.py` `_onchain_ratio_worker` | LST getRatio() адаптеры | 15s, только price_cache (не oracle_price_cache) |
| Uniswap V3 spot | `price_worker.py:1224 _dex_spot_price_worker` | **USDe, cbXRP, SOL** — единственный источник, нет Chainlink-фида | 30s, slot0()/liquidity(), пишет ОБА кэша + `set_onchain_round_seen`; явный код-комментарий: single-block spot, манипулируем на тонких пулах (cbXRP/SOL) |
| CEX (Binance aggTrade WS) | `cex_price_worker.py` | WETH, WBTC, LINK, ARB, GMX, cbETH, AAVE | лид-сигнал 50-150ms, НЕ ground truth; oracle_price_cache пишет только для cbETH (флаг "degraded gate") |
| SVR apply poll | `svr_apply_scheduler.py` | Dual-Aggregator активы (`DUAL_AGGREGATOR_ASSETS`) | см. §3.4 |
| Flashblocks preconf | `services/flashblocks_feed.py` | AnswerUpdated + чужие LiquidationCall/Liquidate/AbsorbCollateral | арминг, не подтверждение — см. §3.3 |

### 3.2 Два независимых канала "цена обновилась → пересчитать HF"

1. **`core/event_bus.py`** — простой `defaultdict(list)` из `queue.Queue`. `price_worker`/`cex_price_worker`/`oracle_tx_worker` публикуют `PRICE_UPDATE`; `workers/hf_worker.py` (Aave-путь) и `workers/morpho_hf_worker.py` подписаны.
2. **`cache/price_cache.py` прямой wake** (в обход event_bus, для sniper_loop): `notify_update(asset)` (:694) — `threading.Event` + asyncio-мост `_wake_hot_loop`; отдельный `notify_oracle_event()` (:599) — быстрая полоса для PRE_EVENT fast lane; третий канал `notify_attack_refresh` (:731) — для attack_refresh/svr_apply_scheduler, чтобы не гоняться за одним и тем же событием со sniper_loop.

Разделение **`price_cache`** (быстрый, может быть CEX-производным, только для побудки) vs **`oracle_price_cache`** (только Chainlink/on-chain, монотонный round-ID guard, единственный источник, которым разрешено авторизовать файр) — намеренное: CEX-тик может разбудить воркер раньше, но никогда не может сам санкционировать ликвидацию.

### 3.3 Flashblocks / preconf-сигнал

`services/flashblocks_feed.py` — на Base нет публичного мемпула, поэтому вместо pending-tx watch — HTTP-поллинг `eth_getBlockByNumber("pending")`/`eth_getLogs(fromBlock:"pending")` (WS `newFlashblocks` недоступен на паблик-тарифе — см. docstring), 200ms в armed-режиме / 1s idle. На `AnswerUpdated`-логе — `set_oracle_pending`+`notify_oracle_event` (**армит, не подтверждает** — по докстрингу файла); подтверждение всё равно приходит с authoritative-стороны (`oracle_tx_worker`'s sealed-block poll). Также отслеживает свои pending-транзакции (более быстрый сигнал инклюзии) и чужие ликвидации (конкурентная форензика).

### 3.4 Chainlink `latestAnswer`-only vs `latestRoundData`

`config.CHAINLINK_LATEST_ANSWER_ONLY = {cbETH, wstETH, weETH, ezETH, wrsETH, LBTC, EURC, syrupUSDC}` — это Aave "Capped" Price-Cap-Adapters; on-chain selector-скан (`eth_getCode`) показал, что они реализуют только legacy `AggregatorInterface` — `latestRoundData()` безусловно ревертит. `price_worker.py:197 _fetch_answer_only_price` обрабатывает это отдельной веткой (round_id=None, updated_at=время чтения). WETH/cbBTC/AAVE (+ tBTC через тот же фид, что cbBTC) — обычные Chainlink proxy, полный `latestRoundData()` с monotonic round-ID guard.

**SVR-примечание:** `svr_apply_scheduler.py` целится в `DUAL_AGGREGATOR_ASSETS={WETH,WBTC,LINK,ARB,AAVE}` (config.py:1862) — комментарии там ссылаются на Arbitrum-форензику 2026-06-12; на Base в `CHAINLINK_FEEDS` вообще нет LINK/ARB/WBTC — этот блок фактически инертный carryover, кроме WETH/AAVE (+LST-композиты через `SVR_AFFECTED_ASSETS`).

`workers/dex_liquidity_worker.py` — отдельно от гейтов: мониторит Uniswap V3/Aerodrome `slot0`+`balanceOf` для `dex_spot_price`/`pool_tvl` (арб-движки), НЕ используется HF-гейтами.

---

## 4. Gate-chain / решение о файре

`workers/sniper_loop.py::_scan_loop` (:268) просыпается на `wait_for_update_aio(2.0)` — событийный wake от price_cache, не фиксированный опрос (`SNIPER_POLL_MS=2000` — это только таймаут фолбэка). Строит кандидатов из `liquidation_index`/`watchlist_cache`, пре-фильтры (executing/cooldown/size/low_profit), скорит (`_candidate_score`), сортирует, зовёт `_adapters.get_adapter_for(pos).try_execute(...)` — для Morpho это `workers/morpho_gate.py::try_execute_morpho`.

### 4.1 Общий 16-гейтовый Aave/legacy chain (`sniper_gates.py::_try_execute_aio_inner`, :841-2071)
Не на живом Morpho-пути напрямую, но это разделяемая инфраструктура (`core/gates/*`) и историческая нумерация, на которую ссылаются комментарии в остальном коде:
GATE0 (executing/same_asset/contract_revert_blocked/cooldown) → GATE1 (avail insufficient) → GATE4 (size, `MIN_DEBT_USD=0.1`..`SKIP_DEBT_USD=10M`) → GATE6 (stale precompute) → GATE5 (low_profit, `MIN_PROFIT_USD=0.0`) → GATE7 (no_precompute) → GATE2 (pool_pre_fire) → GATE_BAL (Balancer depth) → GATE8 (price_drift) → GATE9 (stale_liq_price, `LIQ_PRICE_MAX_AGE_SEC`) → GATE10 (debt-side oracle) → GATE11 (correlated-pair ratio, `0.9997/1.0`) → GATE12 (`oracle_p/liq_price ≥ HF_EXECUTION_THRESHOLD=0.9997`, или `0.99917` если liq_price stale >5s) → GATE12s (SVR applied-price) → Gate12b (positive confirm) → GATE13 (debt-price drift) → freshness/ws_lead/race_lost → fire.

### 4.2 Живой Morpho-путь (`workers/morpho_gate.py::try_execute_morpho`, :90-239) — отдельная, более тонкая цепочка

1. `executing`/`cooldown` (:98-102)
2. Триггер файра — два независимых пути:
   - **ORACLE**: `compute_live_hf_morpho(record) < MORPHO_HF_EXECUTION_THRESHOLD=0.9997` (`0.99917` если liq_price >5s устарел — зеркалит Aave GATE12) (:111-116)
   - **SWEEPER**: свежий on-chain `pos.onchain_hf<1` в пределах `MORPHO_SWEEPER_MAX_AGE_SEC=35.0` (:118-122)
3. `core/gates/safety_floor.py::SafetyGateFloor.check()` — общий протокол-агностичный пол: circuit breaker → warmup → price fresh+sane → position fresh (пропуск если sweeper) → profit/dust
4. `adapter.has_swap_route` — отсечь экзотическую коллатераль без маршрута (:144-146)
5. Экономика (B3б/D3, 2026-08-14): `adapter.estimate_net_profit_usd` — net по тому размеру, который реально уйдёт в файр: `seized_usd×(1−swap_fee)×(1−slippage) − flash − premium − gas` против `max(effective_min_profit, MORPHO_MIN_PROFIT_USD=3.0)`. (Было `debt_usd×liq_bonus − flash_fee − $0.20` — брутто-бонус без единой из издержек, которые и связывают `amountOutMinimum` контракта.)
6. **On-chain confirm — истинный арбитр** (`MORPHO_ONCHAIN_CONFIRM=True`): `confirm_liquidatable()` — свежий Multicall3 (position+market+oracle), fail-CLOSED на любую ошибку RPC. У Morpho нет view `isLiquidatable()`/ws_lead-доктрины кэша, как у Aave — этот вызов и есть авторитетная истина. С B2 он идёт **до** сборки calldata и возвращает третьим элементом свежий `{oracle_price, collateral_raw, borrow_raw}`.
7. Пересборка calldata на подтверждённом состоянии + повторная проверка прибыльности на нём (неприбыльно → skip, не файрим то, что может только реверить)
8. `try_claim` + аллокация nonce из `operator_pool` (Morpho-кошельки регистрируются в `sniper_loop` при старте, `_pick_protocol_lane` раздаёт их round-robin; нет зарегистрированных лейнов → `operator is None` → скип ещё на шаге 6)
9. Подпись **EIP-1559 type-2** и файр через `_fire_async_coro`, `EXEC_PATH_PROTOCOL_MORPHO="protocol_morpho"`

**Ставка газа на шаге 9 (C1, 2026-08-14)** — `cache.gas_cache.get_fire_fee_params_wei(...)`:

```
maxPriorityFeePerGas = clamp(GAS_TIP_PROFIT_PCT × est_profit_usd / eth_usd × 1e18 / MORPHO_GAS_LIMIT,
                             GAS_TIP_FLOOR_WEI, GAS_TIP_MAX_WEI)
maxFeePerGas         = baseFee × GAS_BASEFEE_HEADROOM + tip
```

`est_profit_usd` здесь — уже пере-оценённый на подтверждённом состоянии (шаг 7), а не снапшотный. RAW `baseFee` пишется отдельно от `_gas_price_gwei` (там baseFee×1.15) в `gas_cache.update_base_fee_wei` — из bootstrap'а `sniper_loop` и из `_maintenance_loop` каждые 5s. `GAS_TX_TYPE_2=0` — откат на legacy `gasPrice` одной env-переменной. Aave/Compound-гейты остались на legacy type-0 (оба протокола выключены).

⚠️ **Следствие type-2, которое надо держать в голове:** под EIP-1559 нода проверяет баланс отправителя как `gasLimit × maxFeePerGas`, а не по фактической цене. При `MORPHO_GAS_LIMIT = 1.4M` и tip'е в десятки gwei это десятки миллиэфиров ЗАРЕЗЕРВИРОВАННОГО баланса на каждый файр — см. блокеры в fixplan.

### 4.3 Формула прибыли

Aave-legacy (`analysis/profit_simulator.py::simulate_profit`, :186-474):
```
collateral_received_usd = debt_to_cover_usd × (1 + liq_bonus)
gross_profit_usd        = collateral_received_usd − debt_to_cover_usd
flash_loan_fee_usd      = 0 (если Balancer-eligible) иначе debt_to_cover_usd × FLASH_LOAN_FEE_RATE
swap_fee_usd / slippage_usd = collateral_received_usd × соотв. ставка
gas_cost_usd             = gas_price_gwei×1e-9×gas_estimate × eth_price_usd
expected_profit_usd      = gross_profit − fee − swap_fee − slippage − gas_cost
pgr                       = expected_profit_usd / gas_cost_usd
```
`MIN_PROFIT_USD`/`MIN_PGR=1.05` (`CASCADE_MIN_PGR=1.0` под давлением каскада) гейтятся вне hot-loop, в `decision_worker`/`liquidation_call_monitor`. Morpho использует упрощённый софт-гейт (§4.2 п.5) — реальный бэкстоп — `min_profit_wei`, зашитый прямо в calldata контракта.

### 4.4 DRY_RUN

`config.SNIPER_DRY_RUN = os.getenv("SNIPER_DRY_RUN","false")=="true"` (config.py:429). **В локальном `.env:112` сейчас `SNIPER_DRY_RUN=true`.** Оба пути (Aave `sniper_gates.py:1983-1989` и Morpho `morpho_gate.py:206-212`) в этом режиме печатают `[DRY_RUN] FIRE ...` и **не доходят** до `_fire_async_coro` — весь пайплайн вплоть до on-chain confirm выполняется по-настоящему, только broadcast пропускается. См. расхождение с памятью проекта в §10.

`core/unified_opportunity_engine.py` — подтверждённо мёртвый код (собственный докстринг: "DORMANT... no live producer or consumer"), в живом Morpho-пути роли не играет.

---

## 5. Исполнение / broadcast / подтверждение

### 5.1 Поток от одобренного гейтом кандидата до receipt

1. Гейт зовёт `sniper_broadcast._fire_async_coro`/`_fire_batch_async_coro` (:1065 / :881).
2. `_do_broadcast_aio` (:329) — гонка двух тиров (§5.2), `await asyncio.sleep(0)`×2 форсит суб-таски на сокет до возврата вызывающему.
3. `_fire_forensics_coro` (:934) — логирует, пишет `db.insert_execution_attempt`/`update_execution_attempt_by_id` (статусы `broadcasting→sent/broadcast_fail`) через фоновый `_forensics_drain_loop`, передаёт в `services.receipt_collector.submit(PendingTx(...))`.
4. `receipt_collector_loop` (:818) → `_process_receipt` (:912) → `w3.eth.wait_for_transaction_receipt(timeout=5)`. На `FAIL`/таймаут — ресинк nonce. На receipt — `_classify_revert` → `_cold_finalize_success`/`_cold_finalize_revert_retry`/`_cold_finalize_revert_final`.

**Классификатор с D1 (2026-08-14) — path-aware.** `_classify_revert` / `_detect_competitor` / `_oog_threshold_for_batch` / `_reverify_onchain_hf` получили параметр `path` из `PendingTx.path`; на `protocol_morpho` включаются Morpho-ветки, Aave-ветки не тронуты:

| строка / условие | категория | почему это важно |
|---|---|---|
| `"position is healthy"` | `not_liquidatable` | обычная проигранная гонка — исключена из `MAX_DAILY_LOSS_USD` и не кормит consecutive-счётчик kill switch |
| `"FLP: … profit insufficient"` | `swap_unprofitable` | терминально (проверка `"FL:" in raw` НЕ матчит `"FLP:"`) |
| `"FLP: EXPIRED"` | `revert` (retryable) | следующий тик соберёт calldata заново |
| Panic(0x11) на Morpho | `contract_revert` (over-repay) | раньше уходило в Aave-ветку `pool_no_liquidity` → ложный 6h блок коллатераля |
| газ ≥ 90% `MORPHO_GAS_LIMIT` | `oog_pre_filter` | штатный UniV3-файр стоит 947k и больше не выглядит OOG |
| газ < 100k | на реплей (не `not_liquidatable`) | на Morpho так ревертит только ПРЕ-флеш часть контракта |
| конкурент | Morpho `Liquidate`, ликвидатор из **топика** `caller` | до фикса форензика на Morpho была слепа |

Плюс `_reverify_morpho_hf` — Morpho-версия post-revert re-verify (FIX-2.3). Без неё re-arm на Base был мёртв: `_reverify_onchain_hf` спрашивал Aave `getUserAccountData`, у Morpho-заёмщика позиции в Aave нет → HF=max(uint) → каждая проигранная гонка копилась в `NOT_LIQ_BLOCK`. Re-arm взводит **свои** каналы: `morpho_watchlist` + `morpho_scan_worker.enqueue_priority_admit`.

🔴 **Проверено 2026-08-14 и НЕ починено:** ветка реплея (`w3.eth.call` по `dict(tx)`) несовместима с type-2 tx из C1 — см. блокер №1 в fixplan. Пока он открыт, ни одна строка из таблицы выше на живом файре не сработает.
5. `cache/execution_state.clear_execution(borrower)` на любом терминальном пути; `main.py:695` (gc_daemon) читает `is_any_executing()`, чтобы не делать полный `gc.collect(2)` во время live-файра.

### 5.2 Мультипуть broadcast (`workers/sniper_broadcast.py:131-161`) — два тира гонки, не плоский fan-out

- **PRIMARY** (6 URL, :135-140): `RPC_EXEC_PRIMARY` (пусто на Base → фоллбэк `RPC_NATIVE`), Tenderly, dRPC, publicnode, BlastAPI, Chainstack. Побеждает, если кто-то ответил за `_PRIMARY_TIER_TIMEOUT_SEC=0.25s`.
- **FALLBACK** (14 URL, :141-154): Ankr, dRPC-keyed, Thirdweb-keyed, BlockPI, AllThatNode, Thirdweb no-key, GetBlock, Infura, Dwellir×2, Zan, Tatum, Nodereal, 1RPC — стартует только если PRIMARY не ответил к дедлайну.
- До 20 провайдеров суммарно, только HTTP `eth_sendRawTransaction` через прогретые `aiohttp`-сессии, per-request timeout 0.8s. WSS-сендеры есть в коде, но пустые списки — убраны ради латентности.
- **Никакого Kairos/Timeboost/Express-Lane кода активного нет** — комментарий в файле и в `FlashLiquidatorProtocol.sol:20-24` явно говорят, что это убрано 2026-08-11/12: у Base нет эквивалента Arbitrum Timeboost. `_pick_lane()` — просто round-robin выбор EOA, не имеет отношения к Kairos.
- Газ: `GAS_MULTIPLIER_ATTACK=1.02` — множитель, общий для обоих режимов. Сама модель ставки живёт в гейте (§4.2 шаг 9): Morpho — type-2 с profit-пропорциональным tip'ом, Aave/Compound — legacy `get_fire_gas_price_wei` (floor 0.125 / cap 0.75 gwei). Биддинг-логики поверх этого по-прежнему нет: ставка считается один раз при подписи, замены tx (replace-by-fee) в коде нет.
- Nonce: `cache/execution_state.allocate_nonce`/`reset_nonce` для основного кошелька, `cache/operator_pool.allocate_nonce_for(account)` — по операторским; ресинк с on-chain `pending` только на FAIL/timeout (не на подтверждённый реверт — там nonce уже израсходован).

### 5.3 Операторский пул кошельков

`services/wallet.py::get_all_accounts()` — основной `PRIVATE_KEY` + до 4 legacy `OPERATOR_KEY_1..4` (Aave-путь). Для Morpho — отдельная изоляция: `core/adapters/registry.assign_operators()` читает `MORPHO_OPERATOR_KEY_1..4` (config.py:237-238), биндит их через `adapter.set_operators`. Кошельки Morpho и Aave никогда не пересекаются (комментарий config.py:221-229: каждый кошелёк должен быть `addOperator()`-нут именно на контракте своего протокола — независимые nonce-последовательности). `PROTOCOL_CONTRACTS["morpho"] = MORPHO_CONTRACT_ADDRESS` — Morpho-путь привязан к отдельному деплою, не к общему `CONTRACT_ADDRESS`.

### 5.4 On-chain вызов (`contracts/src/FlashLiquidatorProtocol.sol`)

`liquidateMorpho(marketParams, borrower, seizedAssets, flashAmount, swapPath, minProfitWei)` (:364) → `POOL.flashLoanSimple(...)` (Aave v3 flash loan, :377) → callback `executeOperation` → `_executeMorphoLiquidation` (:579):
- `MORPHO.liquidate(marketParams, borrower, seizedAssets, 0, "")` (:599) — нативный liquidate Morpho Blue, `repaidShares=0` (режим seize-amount). Morpho сам считает, сколько снять: `repaidAssets = seizedAssets × oracle_price / 1e36 / LIF`. Размер `seizedAssets` считает `morpho_adapter.plan_liquidation`: полный коллатераль → кап по глубине маршрута (`MORPHO_MAX_POOL_IMPACT_PCT`, частичная ликвидация) → кламп §3.7 (`repaid ≤ borrow_raw`), `flashAmount = repaid × (1 + MORPHO_FLASH_BUFFER_BPS/1e4)`.

**Контракт v4 (2026-08-14, B3в): два Morpho-пути, не один.**
- `liquidateMorpho` (OP=8) — своп коллатераля на Uniswap V3, как было.
- `liquidateMorphoAerodrome` (OP=11) — плечо на Aerodrome SlipStream (пул адресуется `int24 tickSpacing`, не fee-тиром) + опциональный UniV3-хвост mid→loan. На Base настоящая глубина почти везде именно там: cbETH/WETH $3.91M против $34.9k у UniV3, wstETH/WETH $2.66M против $97.3k, LBTC/cbBTC $3.39M против отсутствия пула вообще.
- Venue выбирает `plan_liquidation` по ожидаемой прибыли (`config.swap_route_candidates`), а не по глубине; при разнице <2% берётся более дешёвый и короткий маршрут.
- `amountOutMinimum` на обоих Morpho-путях привязан к `repaidAssets + premium + minProfit` (не к `flashAmount`) — неизрасходованная часть флеша остаётся на контракте и учтена финальной проверкой `finalBalance >= repayAmount + minProfitWei`.
- Проверено на форке Base против реальных рынков и заёмщиков (`contracts/tests/morpho_aerodrome.test.js`): оба плеча (с хвостом и без), газ 627k / 488k против 947k у UniV3-2-hop — под это поднят `MORPHO_GAS_LIMIT` до 1.4M.
- Своп: `SWAP_ROUTER.exactInput(...)` — **Uniswap V3 SwapRouter02** `0x2626664c2603336E57B271c5C0b26F421741e481`, либо (с v4, 2026-08-14) `AERODROME_ROUTER.exactInputSingle(...)` — **Aerodrome SlipStream** `0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5` + опциональный UniV3-хвост. До v4 Aerodrome-кода в этом контракте не было вообще, и это был не «расхождение доки и кода», а стратегический пробел (см. B3в в docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md).
- Возврат Aave flash loan + `require(finalBalance >= repayAmount + minProfitWei)`, эмит `MorphoLiquidationExecuted`.

**Перепроверено on-chain 2026-08-14 (read-only, `eth_call` на base.org):** по адресу `0x204Ff7DB…` лежит байткод (14 742 байта); иммутабли `MORPHO` = `0xBBBB…FFCb` (Morpho Blue Base), `AERODROME_ROUTER` = `0xBE6D8f0d…`, `SWAP_ROUTER` = `0x2626664c…` (UniV3 SwapRouter02), `POOL` = `0xA238Dd80…` (Aave v3 Base) — все совпадают с конфигом. `operators(addr)` = `true` для всех четырёх адресов из `MORPHO_OPERATOR_KEY_1..4` локального `.env` и для owner'а. То есть контракт заряжен и права розданы; единственное, чего не хватает кошелькам, — ETH (см. блокер №2 в fixplan).

`workers/sniper_oracle.py` — **только чтение**: поллит Chainlink-логи и обновляет локальный price cache; никакого push оракула в контракт не делает.

---

## 6. Kill switch (`core/kill_switch.py`, пороги `config.py:797-810`)

- **Consecutive tech-reverts**: `MAX_CONSECUTIVE_REVERTS=50` (было 10), ×2=100 во время каскада (`aggression_state.is_aggressive()`). → `pause_execution(5min)`.
- **Daily tech loss**: `MAX_DAILY_LOSS_USD=500.0` (было 50), считается через `db.get_daily_loss_usd(exclude_categories=("not_liquidatable","competitor"))` (гоночные потери исключены). → `pause_execution(KILL_SWITCH_SOFT_PAUSE_MIN=45min)` — не 5, а 45 минут (комментарий: достаточно, чтобы 24ч rolling-окно состарилось).
- **Avg PGR**: `MIN_AVG_PGR=0.0` — фактически выключен.
- Soft-pause выставляет `EXEC_PAUSED_UNTIL` и авто-снимается по времени, `KILL_EVENT` не трогает. Hard stop (`KillSwitch._trigger()`) выставляет `KILL_EVENT` перманентно — вызывается только вручную (`/stop_engine`), автоматического триггера в этом файле нет.
- Кто и когда зовёт: `KillSwitch.check()` — из `sniper_loop._maintenance_loop` каждые 10s (в `asyncio.to_thread`, не блокирует event loop). `EXEC_PAUSED_UNTIL` проверяется в начале каждого тика `_scan_loop`, то есть пауза действует и на Morpho-путь.

⚠️ **Экономика исключения race-loss изменилась под C1 и в коде это НЕ учтено.** Исключение `not_liquidatable`/`competitor` из daily loss (FIX-2.5) откалибровано на Arbitrum, где реверт проигранной гонки стоил ≈$0.05 — «цена участия». Под profit-пропорциональным tip'ом (`GAS_TIP_MAX_WEI = 50 gwei`) реверт проигранной гонки стоит газ, фактически потраченный до реверта, по той же ставке — десятки долларов. Автоматического тормоза на суммарный race-loss нет вообще: он только логируется раз в 30 минут (`[KILL SWITCH] daily race loss …`). Подробности и варианты — блокер №4 в fixplan.

---

## 7. Инфраструктурная обвязка

### 7.1 Event bus (`core/event_bus.py`/`event_types.py`)
Настоящий in-process pub/sub (`defaultdict(list)` из `queue.Queue`), но НЕ общая шина везде — реально используется ~16 модулями:
- Publishers: `price_worker`/`cex_price_worker`→`PRICE_UPDATE`; `oracle_tx_worker`→`ORACLE_PRE_UPDATE`; `gmx_oracle_signal_worker`/`hf_worker`→`HF_BATCH`; `fragility_worker`→`FRAGILITY_UPDATE`; `uniswap_ws_worker`→`DEX_PRICE_UPDATE`; `aave_state_listener`→`AAVE_STATE_UPDATE`; `decision_worker`→`RAW_OPPORTUNITY`; `receipt_collector`→`EXECUTION_SUCCESS`.
- Subscribers: `radar_worker`(`PRICE_UPDATE`), `aave_state_worker`(`AAVE_STATE_UPDATE`), `compound_hf_worker`/`morpho_hf_worker`(`PRICE_UPDATE`), `hf_worker`/`decision_worker`(`HF_BATCH`/`HF_CROSS`).
- Типы `EXECUTE_LIQUIDATION`, `NEW_BORROWERS`, `PRESSURE_ALERT`, `CASCADE_DETECTED`, `PERP_LIQUIDATION_EVENT`, `RANKED_OPPORTUNITY`, `PROTOCOL_POSITION_UPDATE`, `ORDERFLOW_SIGNAL` объявлены, но нигде не publish/subscribe — мёртвый резерв.

### 7.2 Очереди (`queues/`)
- **`borrowers_queue.py`** — `PriorityQueue` (HOT/WARM/COLD=0/1/2), дедуп `_in_queue`, backpressure 5000 (дроп COLD)/30000 (дроп всё не-HOT). ~10 продюсеров (Aave/Compound-путь), единственный консьюмер — `hf_batch_worker`. **Morpho этой очередью не пользуется вообще.**
- **`positions_queue.py`** — та же priority-схема (HOT HF<1.02/emergency, WARM 1.02-1.08, COLD≥1.08), плюс периодическая компакция (порог 2000, cooldown 60s), backpressure 5000/20000. ~20+ продюсеров (Aave-путь), консьюмер — `position_breakdown_worker`.
- **`opportunity_queue.py`** — был bounded `PriorityQueue(maxsize=200)` с нулём живых вызывающих (`execution_worker`/`FAST_LANE_ENABLED=False`); удалён физически 2026-08-14 (см. §10.4) — файла больше нет.

### 7.3 Postgres (`db/schema.sql`, форк из SQLite v3, порт 2026-08-04)
Таблицы: `schema_migrations`, `borrowers` (Aave watchlist ядро), **`protocol_borrowers`** (мультипротокол, включая Morpho), `positions`, `opportunities`, `executions`, `kill_switch_log`, `scanner_state` (k/v чекпоинты), `missed_liquidations`, `price_updates`, `pipeline_latency`, `execution_attempts`, `cascade_events`, `rpc_performance_stats`, `oracle_dex_gaps`, `strategy_stats`, `sequencer_metrics`, `worker_health`, `decision_misses`, `liq_gate_skips` (GATE0-12 телеметрия скипов), `svr_events`, `orderflow_signals`, `revert_cooldowns`, `watchlist_live` (слито из отдельного SQLite-файла — комментарий ссылается на WAL-contention как причину), `snapshot_meta`. Комментарий header: булевы остались INTEGER 0/1 (не BOOLEAN) — сознательное решение "вне скоупа диалект-порта".

Ключевые функции `db/database.py`: борроверы (`get_borrower`, `upsert_borrower`, `get_active_borrowers`, `get_deep_scan_borrowers`, `get_accrual_scan_candidates`…), протокол-борроверы (`upsert_protocol_borrowers_bulk`, `get_protocol_hf_buckets`), позиции (`get_near_liquidation_positions`, `get_debt_side_candidates`), исполнение (`insert_execution_attempt`, `get_daily_loss_usd`, `get_avg_pgr`, `get_competitor_stats`), телеметрия (`insert_liq_gate_skip`, `purge_old_telemetry`, `record_worker_health`).

### 7.4 RPC-пулы (детали ролей — см. `docs/RPC_MAP_BASE.md`, здесь только подтверждение соответствия коду)
`rpc_cold_pool.py` — только multicall3/eth_call (hf_batch, breakdown, dex_liquidity), ~19-20 провайдеров, PRIMARY base.org, rate-limit ~2-3 req/s. `rpc_logs_pool.py` — только eth_getLogs, 12-15 провайдеров, ранжированы по потолку диапазона getLogs, score = `0.6×success_rate+0.4×latency`, адаптивное сужение диапазона на ошибках. `rpc_protocol_pool.py` — изолированный близнец cold_pool для Compound/Morpho сканов, отдельный бюджет `PROTOCOL_POOL_RPS` (3 req/s по умолчанию, с 2026-08-14 вынесен в env). Троттл **глобальный на пул**, а `get_protocol_w3()` всегда отдаёт первого доступного провайдера — то есть весь бюджет фактически упирается в один эндпоинт, хотя в ринге их ~20. Телеметрия `get_slot_stats(reset=)` (число вызовов + чистое время ожидания троттла) печатается в heartbeat `[MORPHO_REFRESH]`. `skip_throttle=True` (pre-fire confirm, attack refresh) слот не берёт вообще. Роли из config.py: `RPC_NATIVE`(base.org), `RPC_WARM`(Lava), `RPC_EXEC_PRIMARY`(пусто на Base), `RPC_RECEIPT`/`WS_ORACLE`/`RPC_FLASHBLOCKS_PRECONF_WS`(Alchemy, единственный платный, строго на эти 3 роли), `RPC_COLD_BACKUP`.

### 7.5 Telegram
`tg/notifier.py` — ~21 функция `notify_*` (файры, реверты, kill switch, RPC-деградация, daily report и т.д.). `tg/bot.py` — самописный polling-диспетчер (~35 команд в dispatch-словаре), но реально доступны только 6: `start, status, watchlist, radar, pressure, morpho` (`_ENABLED_COMMANDS`, :62) — остальные отвечают "команда отключена" (Base scope-down 2026-08-12, совпадает с памятью проекта).

### 7.6 Health monitor vs supervisor
`main.py`'s `_worker_supervisor` (:628) — активный: проверяет `thread.is_alive()` для whitelist-воркеров, респавнит мёртвых. `services/worker_health_monitor.py` — пассивный, дополняющий: heartbeat-реестр (`register`/`heartbeat`), только репортит зависшие-но-живые (тред жив, но не тикает) через `/workers`, сам ничего не рестартует.

🔴 **Ни один Morpho-воркер не покрыт ни тем, ни другим (проверено 2026-08-14).** Супервизор работает по `_specs`, который заполняется только из списка `start_workers()`; 7 Morpho-тредов запускаются отдельным блоком `main.py:869-905` голым `threading.Thread(...)` и в `_specs` не попадают. Имена в `_SUPERVISED` (`"refresh"`, `"attack_refresh"`) — это Aave/Compound-воркеры, не `morpho_refresh`/`morpho_attack`. Ни один Morpho-воркер также не зовёт `worker_health_monitor.heartbeat`. Итог: тихая смерть `morpho_refresh` = замороженный watchlist без единого алерта. Это ровно тот класс отказа, под который писался FIX-SUPERVISE-ALL (2026-07-04, breakdown×4 умерли на 15 часов). Подробности — блокер №3 в fixplan.

---

## 8. Ключевые константы (текущие значения, config.py)

| Константа | Значение | Назначение |
|---|---|---|
| `SUPPORTED_PROTOCOLS` | `["morpho"]` | Aave/Compound выключены 2026-08-12 |
| `SNIPER_DRY_RUN` | `true` (локальный `.env:112`) | см. §10 — сервер может отличаться |
| `SNIPER_POLL_MS` | 2000 | фолбэк-таймаут sniper_loop, не фикс. каданс |
| `HF_ATTACK_WINDOW` | 1.10 | окно инициации attack-режима |
| `HF_ATTACK_THRESHOLD` | 1.008 | |
| `HF_EXECUTION_THRESHOLD` | 0.9997 (Aave GATE12) | |
| `MORPHO_HF_EXECUTION_THRESHOLD` | 0.9997 (0.99917 при stale liq_price) | морфо-эквивалент GATE12 |
| `MIN_DEBT_USD` / `MAX_DEBT_USD` / `SKIP_DEBT_USD` | 0.1 / 2,000,000 / 10,000,000 | |
| `MIN_PROFIT_USD` | 0.0 | |
| `MORPHO_MIN_PROFIT_USD` | 3.0 | |
| `MIN_PGR` / `CASCADE_MIN_PGR` | 1.05 / 1.0 | |
| `MORPHO_ONCHAIN_CONFIRM` | `True` | fail-closed on-chain re-check перед файром |
| `MAX_CONSECUTIVE_REVERTS` | 50 (×2=100 под каскадом) | kill switch |
| `MAX_DAILY_LOSS_USD` | 500.0 | kill switch (race-loss исключён — см. §6) |
| `KILL_SWITCH_SOFT_PAUSE_MIN` | 45 | пауза после daily-loss триггера |
| `GAS_MULTIPLIER_ATTACK` | 1.02 | общий множитель обоих режимов |
| **Сайзинг Morpho (B1–B4, B3а)** | | |
| `MORPHO_FLASH_BUFFER_BPS` | 30 (0.30%) | было +1%; v4 больше не берёт своп за неизрасходованный флеш |
| `MORPHO_MAX_POOL_IMPACT_PCT` | 0.005 (0.5% глубины маршрута) | кап `seized` → частичная ликвидация вместо промаха |
| `MORPHO_TX_DEADLINE_SEC` | 120 | разведён с `TX_DEADLINE_SEC=30` (Aave) при TTL precalldata 30s |
| `MORPHO_PRECALLDATA_MAX_AGE_SEC` | 30 | TTL переиспользования (при live confirm недостижим, §2.3) |
| `UNKNOWN_POOL_LIQUIDITY_USD` | 10 000 | некаталогизированный пул считается тонким (fail-small) |
| **Газ Morpho (C1)** | | |
| `GAS_TX_TYPE_2` | `1` (env) | `0` — мгновенный откат на legacy type-0 |
| `GAS_TIP_PROFIT_PCT` | 0.15 | tip = 15% оценки прибыли, размазан по `MORPHO_GAS_LIMIT` |
| `GAS_TIP_FLOOR_WEI` / `GAS_TIP_MAX_WEI` | 0.002 gwei / 50 gwei | пол = fail-safe (файр уходит даже без цены ETH), потолок — абсолютный |
| `GAS_BASEFEE_HEADROOM` | 3.0 | незанятый headroom под type-2 не оплачивается |
| `MORPHO_GAS_LIMIT` | 1 400 000 (env) | замер: 947k UniV3 2-hop / 627k / 488k Aerodrome |
| `GAS_FIRE_FLOOR_WEI` / `GAS_FIRE_MAX_WEI` | 0.125 / 0.75 gwei | только legacy-путь (Aave/Compound, оба выключены) |
| **Пропускная способность** | | |
| `PROTOCOL_POOL_RPS` | 3.0 (env) | глобальный троттл Morpho-пула; замер C4 → цикл 16–20s вместо 5s |
| `MORPHO_CONFIRM_MAX_ENDPOINTS` / `MORPHO_CONFIRM_TIMEOUT_MS` | 2 / 250 | цепочка Alchemy → base.org → publicnode → Lava |
| `MORPHO_CONTRACT_ADDRESS` | `0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE` | **v4, задеплоен 2026-08-14** (Aerodrome/OP=11); верифицирован байткодом — все расхождения с артефактом только immutables. Предыдущий v3 `0x36650e1e…` не стрелял ни разу |

---

## 9. Старт-ап / оркестрация (`main.py`)

Порядок при запуске: `validate_config` → `db.init_db` → RPC-коннект (`RPC_COLD` или `RPC_WARM`) → провайдер-мапы в лог → `_log_startup_contract` (печатает режим/пороги) → `core.adapters.registry.init_adapters()` (протокол-адаптеры + байнд операторских кошельков ДО того, как любой воркер их резолвит) → `bootstrap_prices` (Chainlink + DEX-spot единоразово) → (Aave-only bootstrap функции — сейчас скип, т.к. AAVE_ENABLED=False) → `start_workers` (общие WARM/HOT/misc воркеры + условно Aave-24) → воркер-супервизор → Telegram notifier/bot → Morpho-блок (`main.py:869-905`, условно на `"morpho" in SUPPORTED_PROTOCOLS`): `seed_from_v2_db` синхронно → 7 демон-тредов (`morpho_discovery`, `morpho_census`, `morpho_backfill`, `morpho_ws`, `morpho_refresh`, `morpho_attack`, `morpho_hf`) → daily report scheduler → `while True: sleep(60)`.

`gc_daemon` (main.py:674) и `malloc_trim_daemon` (:710) — фоновая гигиена памяти, не часть бизнес-пайплайна, но влияют на латентность (`gc.disable()` в hot path sniper_loop, ручной `collect()` только в безопасном окне — нет pending oracle и нет in-flight ликвидации).

---

## 10. Расхождения между кодом и документацией/памятью, найденные при аудите

1. **DRY_RUN статус — открыто, требует проверки на сервере.** `.env` — не в git и исключён из rsync-деплоя (`VIRGINIA.md` deploy-секция: `--exclude='.env'`), т.е. локальный и серверный `.env` — заведомо разные файлы. Локальный репозиторий (проверено 2026-08-14): `SNIPER_DRY_RUN=true`. Память проекта (`VIRGINIA.md`, обновлена 2026-08-12 21:12 UTC) утверждает `SNIPER_DRY_RUN=false` на сервере с этой даты. **Код это не противоречие** — но перед любым выводом "бот сейчас палит по-настоящему" нужно проверять именно серверный `.env` (`ssh ... cat /opt/le-base/.env | grep SNIPER_DRY_RUN`), а не локальный репозиторий. Ничего не поправлено — это не баг кода, это операционная проверка, которую нужно сделать руками на сервере.
2. **DEX-венью для свопа в Morpho-контракте — закрыто, было неверное прочтение с моей стороны, не баг.** Первая версия этого документа ошибочно назвала это расхождением с памятью `project_le_base_phase6_dex_venue_research_2026-08-11.md`. Перепроверено: Aerodrome SlipStream добавлен только в `FlashLiquidator.sol` (Aave-путь, сейчас неактивен) — commit `ed5f0275` (Phase 7, 2026-08-12) прямо пишет в докстринге `FlashLiquidatorProtocol.sol` v3: *"this contract has no Camelot/Algebra code — that was Aave-path-only, in FlashLiquidator.sol"*. У Morpho-контракта никогда не было Camelot, который нужно было бы заменить на Aerodrome — он корректно и намеренно остаётся на **Uniswap V3 SwapRouter02**. Память проекта и код здесь согласованы, менять нечего.
3. **"OP=8 dead core" комментарий — исправлено.** `core/adapters/morpho_adapter.py` (докстринг модуля + докстринг `try_execute`) и `workers/morpho_gate.py` несли комментарии "🔴 OP=8 reverts until the contract is redeployed" и целый блок "SPRINT S0 (scaffold + config) SCOPE", описывающий файл как нереализованный заглушечный код. Оба комментария относились к раннему спринту (S0/C1) и не отражали код: `try_execute` давно не стаб, а реально вызывает `try_execute_morpho`; контракт передеплоен и верифицирован байткодом 2026-08-12 (см. VIRGINIA.md). Комментарии переписаны на текущее состояние (2026-08-14) — теперь корректно говорят, что файр гейтится только `SNIPER_DRY_RUN`, а не контрактным блокером.
4. **Мёртвый код — удалено.** `queues/opportunity_queue.py` (ноль импортов где-либо в репозитории, подтверждено грепом) удалён физически. 10 неиспользуемых констант в `core/event_types.py` (`EXECUTE_LIQUIDATION`, `NEW_BORROWERS`, `PRESSURE_ALERT`, `CASCADE_DETECTED`, `PERP_LIQUIDATION_EVENT`, `RANKED_OPPORTUNITY`, `PROTOCOL_POSITION_UPDATE`, `ORDERFLOW_SIGNAL`, `CEX_PRICE_UPDATE`, `ORACLE_PENDING_UPDATE`) удалены — каждая проверена на ноль ссылок вне файла определения перед удалением. `core/unified_opportunity_engine.py` НЕ тронут: его докстринг уже честно помечает себя как DORMANT и объясняет почему, плюс `tg/bot.py` всё ещё читает его `get_engine()` для read-only статистики — не мёртвый код, а корректно самоописанный дормант.
5. **`morpho_oracle_cache` — write-only, вопреки тому, что писала первая версия §2.4.** Кэш заполняют `morpho_scan_worker._publish` и `morpho_gate` (после confirm'а), а `is_fresh`/`MORPHO_ORACLE_PRICE_MAX_AGE_SEC` не читает никто (грепом: единственный потребитель — `scripts/dryrun_morpho_demo.py`, для печати счётчика). Свежесть per-market оракула фактически обеспечивает только сам on-chain confirm, который читает `oracle.price()` заново. Это не баг (авторитет на месте), но фразу «per-market authority enforced by … + morpho_oracle_cache freshness» в докстринге адаптера читать буквально нельзя.

6. **`confirm_liquidatable` считает HF на НЕ начисленных процентах.** `market(id)` отдаёт сохранённые `totalBorrowAssets`, а Morpho's `liquidate` первым делом делает `_accrueInterest` — значит реальный долг на момент исполнения чуть выше нашего, а наш HF чуть выше реального. Направление безопасное (скорее не выстрелим, чем выстрелим зря, и кламп §3.7 остаётся консервативным), масштаб на минутах — сотые доли базисного пункта. Но на позиции ровно на границе конкурент, который начисляет проценты сам, увидит её ликвидируемой раньше нас.

7. **`has_swap_route` не проверяет, что loan-токен вообще есть у Aave.** Флеш-заём берётся `POOL.flashLoanSimple(this, loanToken, …)`, а гейт пускает любой `loan_sym ∈ COLLATERAL_WHITELIST ∪ DEBT_TOKENS ∪ STABLECOINS`. `STABLECOINS` намеренно шире резервов Aave Base (там USDT и DAI, которых у Aave на Base нет — комментарий у самого множества это фиксирует). Рынка Morpho с loan=USDT/DAI на Base сейчас нет (проверено через blue-api 2026-08-14: весь объём в USDC, дальше WETH/EURC/jEUR/msETH/MXNB/eUSD — все не-Aave токены и так отсекаются, потому что не входят ни в одно из трёх множеств), но Morpho пермиссионлесс, и такой рынок может появиться в любой день → файр, реверт на flashLoanSimple, сожжённый газ. Правильный гейт — «loan-токен является резервом Aave Base», а не «известен движку».

8. **Инертный Arbitrum-carryover в SVR-конфиге — пояснено, не удалено.** `config.DUAL_AGGREGATOR_ASSETS = {WETH, WBTC, LINK, ARB, AAVE}` — форензика с Arbitrum; на Base `CHAINLINK_FEEDS` не содержит WBTC/LINK/ARB вообще, так что членство этих трёх в множестве недостижимо во время выполнения (реально работают только WETH/AAVE). Добавлен поясняющий комментарий в `config.py`; сам набор не тронут — оставлен на случай появления этих фидов на Base.

---

## Источники (файлы, реально прочитанные при подготовке документа)

`main.py`, `config.py`, `services/morpho_discovery.py`, `services/morpho_census_api.py`, `services/morpho_ws_discovery.py`, `services/morpho_seed.py`, `services/morpho_positions_fetcher.py`, `workers/morpho_scan_worker.py`, `workers/morpho_attack_refresh.py`, `workers/morpho_hf_worker.py`, `core/adapters/morpho_adapter.py`, `core/adapters/base.py`, `core/adapters/registry.py`, `cache/morpho_watchlist.py`, `cache/morpho_record_cache.py`, `cache/morpho_asset_index.py`, `cache/morpho_oracle_cache.py`, `workers/price_worker.py`, `services/chainlink_aggregators.py`, `workers/cex_price_worker.py`, `workers/oracle_tx_worker.py`, `services/flashblocks_feed.py`, `workers/svr_apply_scheduler.py`, `cache/price_cache.py`, `workers/dex_liquidity_worker.py`, `workers/sniper_loop.py`, `workers/sniper_gates.py`, `workers/morpho_gate.py`, `core/gates/safety_floor.py`, `core/gates/circuit_breaker.py`, `core/gates/price_sanity.py`, `core/unified_opportunity_engine.py`, `core/execution_paths.py`, `analysis/profit_simulator.py`, `workers/sniper_broadcast.py`, `workers/sniper_state.py`, `workers/sniper_oracle.py`, `services/raw_rpc_sender.py`, `services/wallet.py`, `services/receipt_collector.py`, `contracts/src/FlashLiquidatorProtocol.sol`, `contracts/scripts/deploy_protocol_morpho.js`, `core/kill_switch.py`, `core/event_bus.py`, `core/event_types.py`, `queues/borrowers_queue.py`, `queues/positions_queue.py`, `db/schema.sql`, `db/database.py`, `services/rpc_cold_pool.py`, `services/rpc_logs_pool.py`, `services/rpc_protocol_pool.py`, `tg/notifier.py`, `tg/bot.py`, `services/worker_health_monitor.py`, `.env` (только для проверки флагов, не для копирования секретов).
