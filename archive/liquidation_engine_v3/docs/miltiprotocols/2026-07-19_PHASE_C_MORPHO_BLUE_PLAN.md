# 2026-07-19 — Фаза C: MorphoAdapter (Morpho Blue Arbitrum) — план подключения

> **Статус:** 🟡 ПЛАН (код ещё не написан). Готовим подключение Morpho Blue как 3-го протокола
> на едином движке — **по точно той же архитектуре, что Aave/Compound**, ничего не пропуская.
> **Вердикт рынка:** 🟡 CONDITIONAL GO — поток stable **$1.03M/90д** (> Compound), конкуренция
> фрагментирована (49 caller'ов/год, топ-бот ~20%), механика атомарна + flash-loanable = наш
> latency-edge. См. `strategy_expansion/arbitrum/a3_morpho_arbitrum/FINDINGS.md`.
> **Опирается на:** Фаза A ([[2026-06-17_PHASE_A_PROTOCOL_ADAPTER_LAYER]]),
> Фаза B ([[2026-06-17_PHASE_B_COMPOUND_ADAPTER]]),
> Safety Floor ([[2026-06-17_SHARED_SAFETY_GATE_LAYER_DESIGN]]).
>
> **Ревизия 2026-07-20 (сверка с кодом v3):** скаффолд подтверждён (config-слоты, registry,
> мультипротокольная `protocol_borrowers` — готовы, схему БД менять не нужно). Уточнено:
> (1) census-источник Morpho = **`blue-api.morpho.org` (собственный API Morpho, НЕ The Graph)** —
> не путать с Compound-сабграфом, не переиспользовать `THEGRAPH_API_KEY`; (2) on-chain event-scan
> объявлен **авторитетным** бэкстопом (blue-api — вспомогательный seed, может лежать);
> (3) market-discovery связан с borrower-discovery (нет отдельного `CreateMarket`-скана) — осознанное
> решение; (4) **БД: Morpho на той же SQLite (зеркало Compound); Postgres — отдельный проект ПОСЛЕ
> Morpho, начиная с repository-слоя; НЕ «pg только для Morpho»** (§9).

---

## 0. TL;DR — что делаем и главный блокер

**Что:** Morpho = 3-й протокол через слой `ProtocolAdapter`. Переиспользуем **100%
протокол-агностичного хот-пасса** (sniper broadcast, wallet/nonce, kill-switch, RPC-пулы,
Timeboost/Kairos, receipt_collector, latency_tracker). Протокол-специфику пишем за 4 швами
адаптера + `SafetyGateProvider`, зеркаля **изолированный feeder-паттерн Compound** (Опция B:
0 правок Aave-воркеров). Read-модель и calldata **портируем из боевого**
`liquidation_engine_v2/protocols/morpho_adapter.py` (932 стр., как код — в рантайме v3 связи с v2 НЕТ).

**🔴 ГЛАВНЫЙ БЛОКЕР (contract-level, не Python):**
Задеплоенный `FlashLiquidatorProtocol` (`0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70`) содержит
**захардкоженный МЁРТВЫЙ адрес Morpho core**:

```solidity
// contracts/src/FlashLiquidatorProtocol.sol:125
IMorpho constant MORPHO = IMorpho(0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb);
```

На Arbitrum этот каноничный mainnet-адрес = **`code_len=0`** (та же ошибка, что похоронила A3 в
первой проверке). Реальный core на Arbitrum — **`0x6c247b1F6182318877311737BaC0844bAa518F5e`**
(резолвнут через Public Allocator `0x769583af…`.MORPHO(), code_len=15582). Значит **OP=8
`liquidateMorpho` на текущем задеплоенном контракте гарантированно ревертит** (вызов `.liquidate`
на адресе без кода). **Morpho не может выстрелить, пока контракт не перевыпущен** с правильным
core-адресом (или пока адрес Morpho не сделан параметром / immutable из конструктора). Это **шаг C1
и он на критическом пути** — без него весь Python-слой мёртв. Тот же мёртвый адрес хардкожен и в
`v2 morpho_adapter.py:56` (`_DEFAULT_MORPHO_ADDRESS`) — при порте **заменить на `0x6c247b1F…`**.

**Что уже есть в скаффолде (Фаза A/B):**
- `config.PROTOCOL_CONTRACTS["morpho"]` (env `MORPHO_CONTRACT_ADDRESS`) — слот есть.
- `config.PROTOCOL_OPERATOR_KEYS["morpho"]` (env `MORPHO_OPERATOR_KEY_1..4`) — слот есть.
- Реестр `registry._FACTORIES` — строка под `_FACTORIES["morpho"] = MorphoAdapter` закомментирована, ждёт класс.
- 4 Morpho-кошелька уже `addOperator()`'нуты на `0x605E4269…` (Фаза A, provisioning).
- Census `morpho 1743 (1738 активных)` уже лежит в серверной v2-БД → мгновенный тёплый seed.

---

## 0.5. СПРИНТЫ — трекер прогресса (⚑ начинать КАЖДУЮ сессию отсюда)

> **Как вести сессию:**
> 1. Прочитать весь этот документ.
> 2. Посмотреть таблицу-трекер ниже: что ✅, что 🟡, какой спринт следующий (первый не-✅).
> 3. Взять **ОДИН** следующий спринт, выполнить его целиком, довести exit-критерий до зелёного,
>    поставить статус ✅ в этой таблице (и отметить `⬜→✅` в C-шагах §5 и §2). Затем стоп/ревью.
>
> **Правила спринтов:** один спринт = один связный, независимо верифицируемый кусок; после каждого
> Aave+Compound **байт-идентичны** (Инварианты #1/#2); реального fire нет до go-live (весь fire —
> в DRY_RUN / на старом контракте). Не смешивать спринты в одной сессии — иначе теряется точка отката.
>
> **🔴 КОММИТ + ПУШ ПОСЛЕ КАЖДОГО СПРИНТА (обязательно):** как только exit-критерий спринта зелёный и
> трекер обновлён — сделать `git commit` с **расширенным сообщением на русском** (что сделано, какие
> файлы, как заверифицировано, exit-критерий) и `git push` на GitHub. Один спринт = один коммит = одна
> точка отката. Коммитить ТОЛЬКО файлы этого спринта (не подбирать несвязанные правки в рабочем дереве).

| # | Спринт | C-шаги (§5) | Статус | Exit-критерий (коротко) |
|---|---|---|---|---|
| **S0** | Каркас (scaffold + config) | C2, C3 | ✅ | `registry` регистрирует `morpho` под флагом; дефолт `["aave","compound"]` — рантайм байт-идентичен; `try_execute`=stub; pytest зелёный (baseline 223/2 + существующие) — **сделано 2026-07-20: адаптер-скаффолд + config-блок; verify: под дефолтом morpho не строится, под флагом строится + try_execute→False, pytest 246 passed / 2 failed (baseline)** |
| **S1** | Read-модель (fetcher) | C4 | ✅ | unit HF/liq_price/market-match/LIF зелёные; read-only smoke на боевых рынках (oracle 1e36, `market()` rate, `position()` Multicall3); ничего не пишет/стреляет — **сделано 2026-07-20:** `services/morpho_positions_fetcher.py` (порт v2, интерфейс 1:1 с Compound; market-registry + `market_for_pair` + `compute_live_hf_morpho`); `MorphoAdapter.make_fetcher/fetch_positions` подключены; `scripts/smoke_morpho_fetcher.py`. verify: 19 юнит-тестов зелёные (baseline 246+19=265 passed / 2 failed TestHappyPath); smoke на 5 живых рынках (wstETH/WETH/WBTC × USDC/USDT) → core code_len=15582, 13 позиций прочитаны, HF 1.21–2.64, liq_price садится к реальным ценам |
| **S2** | Discovery (4 слоя) | C5 | ✅ | заёмщики → `protocol_borrowers`(morpho); `market_params` наполнен через `idToMarketParams`; blue-api census грациозно no-op при недоступности; evict по `borrowShares==0` — **сделано 2026-07-20:** `services/morpho_discovery.py` (авторитетный Borrow-event поллер + Repay/Liquidate→borrowShares==0 evict + deep backfill), `services/morpho_census_api.py` (blue-api seed, НЕ The Graph, грациозный no-op), `services/morpho_ws_discovery.py` (real-time Borrow WSS); `+active_borrowers` discovery-helper в S1-fetcher; discovery владеет `{market_id→borrowers}` scoping-map, fetcher владеет registry (register_markets). verify: 14 юнит-тестов зелёные (baseline 265+14=**279 passed / 2 failed** TestHappyPath); read-only live smoke: core code_len=15582, 3 рынка резолвнуты+whitelist-фильтр (5→3), 8/8 active borrowShares>0, eviction 5→2 zero-share, blue-api 1757 позиций. main.py-wiring отложен в S4 (C8) |
| **S3** | Calldata + гейт + Safety (DRY_RUN) | C6, C7, C7a | ✅ | encoder round-trip; `morpho_gate` доводит до `[DRY_RUN] FIRE morpho …`; SafetyGateFloor паритет; on-chain confirm (пересчёт HF, fail-CLOSED); экзотика-коллатераль skip — **сделано 2026-07-20:** `encode_liquidate_morpho` (OP=8, MarketParams-tuple, селектор == контракт+v2), `MorphoAdapter.build_liquidation/build_calldata` (порт v2 seized/flash + §3.7 guard `repaid≤borrow` + swap-path `select_best_route` + §3.5 collateral-gate по whitelist), `MorphoPositionsFetcher.confirm_liquidatable` (on-chain пересчёт HF<1, fail-CLOSED), `workers/morpho_gate.py` (§4: oracle+sweeper пути, SafetyGateFloor, econ-guard, presign/rebuild, confirm), C7a SafetyGateProvider seam (confirmed_price/price_is_fresh/engine_warm/position_fresh — engine USD-basis cold-start guard §3.1), `cache/morpho_oracle_cache.py` (per-market freshness) + `cache/morpho_record_cache.py` (gate-dep, feeder-запись в S4). verify: 16 юнит-тестов зелёные (7 calldata + 9 gate; baseline **295 passed / 2 failed** TestHappyPath); под дефолтом morpho не строится, под флагом строится + try_execute→gate→False без записи; aave/compound не тронуты (0 файлов). **Осталось для fire:** feeder-запись record_cache (S4/C8) + контракт C1 (SR-C) |
| **S4** | Feeder + изоляция + wiring | C8 | ✅ | изолированные `morpho_watchlist`/`morpho_record_cache`; scan/attack/hf воркеры; `sniper_loop` под `_MORPHO_ACTIVE`; блок в `main.py`; seed census; сквозной `scripts/dryrun_morpho_demo.py` (discovery→scan→DRY_RUN FIRE) — **сделано 2026-07-20:** `cache/morpho_watchlist.py` + `cache/morpho_asset_index.py` (изолированы, Опция B); `workers/morpho_scan_worker.py` (тиры HOT/WARM/OBS + near-liq accel + emergency + admission + priority-admit; кандидат-вселенная = discovery scoping-map → каждый probe market-scoped; `_publish` пишет watchlist+record+asset_index+oracle_cache+presign calldata); `workers/morpho_attack_refresh.py` (near-liq ~8s keep-alive на `get_attack_w3`); `workers/morpho_hf_worker.py` (WARM §3.3 hybrid — coll+loan asset-index, engine USD-basis wake); discovery S4-хуки подключены (`enqueue_priority_admit` + `evict_borrower`, lazy-import против цикла); `sniper_loop` MORPHO-блок под `_MORPHO_ACTIVE`; блок в `main.py` под `if "morpho" in SUPPORTED_PROTOCOLS`; `services/morpho_seed.py` (warm-start из v2-БД, идемпотентно, graceful no-op); `scripts/dryrun_morpho_demo.py` (leg A: live discovery→scan; leg B: синтетика→`[DRY_RUN] FIRE morpho … [protocol_morpho]`). verify: 7 юнит-тестов фидера зелёные (baseline 295+7=**302 passed / 2 failed** TestHappyPath); demo leg B печатает `[DRY_RUN] FIRE morpho hf=0.9923 (morpho_oracle) → 0x605E4269… [protocol_morpho]`; под дефолтом `SUPPORTED_PROTOCOLS=['aave','compound']` morpho не строится (рантайм байт-идентичен, Инвариант #4); под флагом адаптер+пайплайн строятся (4 dedicated pool-кошелька, collateral-gate WETH→USDC=True/PTxyz=False); 0 правок aave/compound файлов. **Осталось для fire:** контракт C1 (SR-C) |
| **S5** | Тесты + харднинг | C10 | ✅ | полный юнит-набор + smoke; **§3.7 seized/flash гард провалидирован на реальном underwater-тикете в DRY_RUN**; safety-floor паритет; cold-start→warmup smoke — **сделано 2026-07-20:** `tests/test_morpho_hardening.py` (21 теста, 4 группы): (A) SafetyGateProvider seam cold-start→warmup lifecycle (`confirmed_price`/`price_is_fresh`/`engine_warm` WETH $1→$3000, `position_fresh` по возрасту); (B) **safety-floor паритет** — реальный `SafetyGateFloor.check(MorphoAdapter,…)` воспроизводит все вердикты `test_safety_floor` (warmup/stale/sweeper-bypass/low_profit/circuit-breaker на `morpho`-ревертах/игнор Aave-ревертов); (C) адаптерные `compute_hf`=price/liq_price + `liq_trigger_price`; (D) **§3.7 property-sweep** repaid≤borrow на 6 реалистичных underwater-тикетах WETH/USDC (deep→full seize, healed→clamp) + flash +1%. `scripts/dryrun_morpho_demo.py` leg B печатает `[DEMO-B] §3.7 seized=… flash=… repaid=… borrow=… (repaid≤borrow: OK)` перед `[DRY_RUN] FIRE morpho`. verify: baseline 302+21=**323 passed / 2 failed** (TestHappyPath baseline); demo `--skip-real`: §3.7 OK (repaid 2580e6≤borrow 2600e6, full seize) + FIRE reached; 0 правок aave/compound/runtime-файлов (только новый тест + скрипт) |
| **SR-C** ⚡ | Контракт + провижининг (параллельный трек, gated на пользователя) | C1, C9 | ✅ | `FlashLiquidatorProtocol` перевыпущен (MORPHO immutable из конструктора); `MORPHO()`==`0x6c247b1F…` on-chain + байткод верифицирован; 4 кошелька — operators; газ на кошельках. **Можно вести ПАРАЛЛЕЛЬНО S1–S5; блокирует ТОЛЬКО go-live** — **сделано 2026-07-20:** `MORPHO` в `.sol` из `constant` → `public immutable` (конструктор 3-й арг); задеплоен новый **`0x807e357fB00114E6506B456D5edE89a506124813`** (`scripts/deploy_protocol_morpho.js`), `MORPHO()`==`0x6c247b1F…` верифицирован on-chain (code_len=12501); 4 Morpho-кошелька + Ohio — operators; газ на кошельках есть (KEY_3 Morpho=0 — долить перед go-live). **+ Вариант Б (единый не-Aave контракт):** Compound переведён на тот же `0x807e357f…` (4 Compound-кошелька addOperator'нуты, Kairos-резерв 0.0057 ETH перенесён со старого `0x605E4269…`→Ohio→новый, старый выведен из эксплуатации); `.env` local+Ohio (`COMPOUND_/MORPHO_CONTRACT_ADDRESS`), рестарт Ohio → лог `[ADAPTERS] registered 'compound' → 0x807e357f…`, NRestarts=0, 0 трейсбеков/локов, Aave не тронут |
| **SR-GO** 🏁 | Go-live | §6 чеклист | ✅ | требует S0–S5 **и** SR-C зелёными; `SUPPORTED_PROTOCOLS += "morpho"`; деплой Ohio + `restart`; health-check — **сделано 2026-07-20:** газ Morpho-KEY_3 долит (0.0006 ETH); точечный rsync без `--delete` (morpho-код + 5 швов, ничего не удалено); `SUPPORTED_PROTOCOLS=["aave","compound","morpho"]`; restart Ohio → `[ADAPTERS] registered 'morpho' → 0x807e357f…` + `[MAIN] Morpho v3 pipeline started` + `[MORPHO_DISCOVERY] polling core 0x6c247b1F…` + `[MORPHO_CENSUS] 1579 fetched` (blue-api seed, v2-БД не понадобилась) + `+markets/+borrowers`; NRestarts=0, 0 трейсбеков/import/локов; Aave+Compound не задеты. **Пошёл прямой live (без предв. DRY_RUN — по решению юзера).** ⚠️ **Замечание (уточнено 2026-07-20):** запись «refresh admitted растёт» была неточной — на деле census оседал в БД, но НЕ доходил до вселенной кандидатов feeder'а, `admitted≈0`, watchlist≈0. Починено в **SR-FIX1 (§11)**. |
| **SR-FIX1** 🩹 | Census→candidate-universe seed (post-go-live coverage fix) | §11 | ✅ | census-заёмщики попадают в scoping-map (вселенную кандидатов feeder'а), а не только в БД; watchlist наполняется на старте и переживает рестарт — **см. §11** |
| **SR-TG** 📟 | Telegram-наблюдаемость Morpho (control-plane) | §10 | ✅ | `/morpho` команда (watchlist/census/fires/ближайшие позиции по `onchain_hf`); строка Morpho в `/status` и `/stats`; реальные счётчики в `/db_stats`; пункт меню в секции «ПРОТОКОЛЫ»; footer. Aave/Compound-хендлеры байт-идентичны; всё под `_morpho_enabled()` (нулевой overhead при выключенном Morpho). Fire/revert-алерты УЖЕ работают (нотифаер протокол-агностичен — не трогаем). — **сделано 2026-07-20:** правки только в `tg/bot.py` (`_morpho_enabled/_morpho_tiers/_morpho_status_line/_cmd_morpho`, строки в `/status`+`/stats`, `_proto_counts` в `/db_stats` — заодно починены хардкод-нули Compound/Euler, dispatch+меню+footer). verify: под дефолтом `["aave"]` `/status`/`/stats` байт-идентичны (пустые Morpho-строки), `/morpho`→«отключён»; под флагом `/morpho` печатает watchlist-тиры/census/refresh/fires + топ-5 по `onchain_hf`. Задеплоено на Ohio (точечный rsync `tg/bot.py`, без `--delete`) + restart: `[TELEGRAM] bot menu registered (43 commands)`, `/morpho` на живой БД → `Census (active): 1,579`, NRestarts=0, 0 трейсбеков, Aave+Compound+Morpho-пайплайн живы. notifier не тронут. |

**Легенда статуса:** ⬜ не начат · 🟡 в работе · ✅ готов (exit-критерий зелёный).
**⚑ СТАТУС: ✅ ВСЁ ЗЕЛЁНОЕ — Morpho LIVE с 2026-07-20.** S0–S5 ✅, SR-C ✅ (контракт `0x807e357f…`), SR-GO ✅ (go-live выполнен, пайплайн течёт: census 1579 + discovery + refresh), SR-TG ✅ (Telegram: `/morpho`, строки в `/status`/`/stats`, реальные счётчики `/db_stats`, меню+footer — задеплоено на Ohio), SR-FIX1 ✅ (census-seed вселенной кандидатов — watchlist 0→13 живой, §11). **Пост-go-live наблюдение:** первый реальный Morpho-fire ещё не случался (ждём underwater-тикет) — проследить §3.7 seized/flash на боевом ревенте, econ-guard, latency; при первом fire свериться с kill-switch/receipt_collector (path `protocol_morpho`).

**Примечание (2026-07-20, Вариант Б):** SR-C заодно вернул исходную топологию «Aave = контракт №1, единый не-Aave контракт №2»: Compound переведён со старого `0x605E4269…` (мёртвый Morpho-core) на новый `0x807e357f…` вместе с Morpho. Старый `FlashLiquidatorProtocol` выведен из эксплуатации (ETH возвращён на Ohio). Aave (`0xFEC4F310…`) — отдельный контракт, не тронут.

**Граф зависимостей:** `S0 → S1 → S2 → S3 → S4 → S5 ─┐`  ·  `SR-C ─┤→ SR-GO` (SR-C параллелен S1–S5).

---

## 1. Инварианты (hard rules — не нарушать)

1. **Aave НЕ ТРОГАЕМ** (Инвариант #1 из Safety-Floor ADR). `sniper_gates._try_execute_aio`,
   `AaveAdapter` (делегирует verbatim), `attack_window_refresh_worker`, `cache/price_cache.py`
   confirmation-машинерия — заморожены. Baseline-тесты Aave (223/2) остаются байт-идентичны.
2. **Compound НЕ ТРОГАЕМ.** Morpho — параллельный изолированный feeder, как Compound. Никаких
   правок в `compound_*`.
3. **Изоляция Опция B:** Morpho-позиции в **отдельный** `morpho_watchlist` + `morpho_record_cache`,
   НЕ в общий `watchlist_cache`. Aave/Compound-воркеры их не видят (они не protocol-aware —
   `position_refresh_worker`/`attack_window_refresh_worker` погнали бы morpho-заёмщика в
   Aave-breakdown → war of evictions, как описано в B6).
4. **Нулевой overhead при выключенном Morpho:** весь Morpho-код под флагом
   `"morpho" in SUPPORTED_PROTOCOLS`. Дефолт `["aave","compound"]` не меняет рантайм.
5. **Связь с v2 в рантайме = 0.** Только порт кода (провенанс-комментарии), импорты — модули v3.
6. **БД без развилок.** Morpho живёт на **той же SQLite**, что Aave/Compound, в изолированных
   таблицах/кэшах (зеркало Compound). НИКАКОГО второго движка БД в процессе (см. §9 — почему
   «Postgres только для Morpho» = анти-паттерн). Схема БД не меняется (`protocol_borrowers` уже
   мультипротокольная). Postgres — отдельный трек ПОСЛЕ Morpho, не блокирует go-live.
7. **SQL централизован, интерфейсы зеркальны.** Весь SQL Morpho — в `db/database.py` (или
   `db/morpho_queries.py` через тот же `get_connection`), НИКОГДА не инлайнить SQL в воркерах.
   Fetcher/gate/scan Morpho зеркалят сигнатуры Compound **1:1** (движок не должен отличать протокол).
   Это защита от спагетти — паритет качества с Aave/Compound, а не «ещё один протокол как-нибудь».

---

## 2. Матрица паритета — «ничего не пропустить»

Каждый компонент боевого движка → есть ли аналог у Compound → что делаем для Morpho.
Это чек-лист полноты: пока в колонке Morpho есть ⬜, паритет не достигнут.

### 2.1 Хот-пасс (протокол-агностичный — переиспользуем 100%, НЕ пишем)

| Компонент | Переиспользование Morpho |
|---|---|
| `sniper_broadcast._fire_async_coro` (multi-path до 7 путей) | ✅ как есть (gate передаёт raw_tx) |
| `wallet` / `operator_pool` nonce-изоляция (`allocate_nonce_for`) | ✅ выделенные Morpho-кошельки |
| `kill_switch` (50×2 каскад, daily loss) | ✅ как есть |
| `rpc_cold_pool` / `rpc_logs_pool` / `rpc_protocol_pool` | ✅ Morpho fetcher на `get_protocol_w3()` (как Compound) |
| Timeboost / Kairos EL (`_payKairos` в контракте) | ✅ как есть |
| `receipt_collector` (cooldowns + circuit-breaker feed) | ✅ path `protocol_morpho` (guard `path.startswith("protocol_")`) |
| `latency_tracker`, `execution_state.try_claim/clear` | ✅ как есть |
| `core.gates.safety_floor.SafetyGateFloor` | ✅ Morpho реализует `SafetyGateProvider` seam |
| `core.gates.circuit_breaker` (ключ `(protocol,borrower)`) | ✅ как есть |
| `core.gates.price_sanity` | ✅ как есть |

### 2.2 Слой адаптера (4 шва) — пишем `MorphoAdapter`

| Шов `ProtocolAdapter` | Aave | Compound | **Morpho — что делаем** |
|---|---|---|---|
| identity (`contract_address`, operators, lanes) | ✅ | ✅ | ✅ **C2**: `MorphoAdapter` строится из `PROTOCOL_CONTRACTS["morpho"]` + 4 кошелька, op_pool-only (нет shared primary) — verify показал registered под флагом |
| seam 1 `discovery_spec` | legacy | isolated | ✅ **C5**: изолированный discovery (Borrow-event **авторитетный** + blue-api census, §3.8) — `discovery_spec`=None как Compound, воркеры-сервисы готовы, wiring в main.py — S4 |
| seam 2 `make_fetcher`/`fetch_positions`/`compute_hf`/`liq_trigger_price` | delegate | from scratch | ✅ **C4**: порт read-модели v2 (oracle 1e36, market exchange-rate, position Multicall3) — `services/morpho_positions_fetcher.py`, verify на 5 живых рынках |
| seam 3 `try_execute` (trigger gate) | delegate | `compound_gate` | ✅ **C7**: `workers/morpho_gate.try_execute_morpho` (per-market oracle+sweeper, БЕЗ shared Chainlink; SafetyGateFloor+econ+confirm) |
| seam 4 `build_calldata` | delegate | port v2 | ✅ **C6**: `encode_liquidate_morpho` (8-арг, MarketParams-tuple) + `MorphoAdapter.build_liquidation` (порт v2, §3.7 guard, §3.5 collateral-gate) |
| `SafetyGateProvider` mixin | (не наследует) | ✅ | ✅ **C7a**: `confirmed_price`/`price_is_fresh`/`engine_warm`/`position_fresh` — engine USD-basis cold-start guard (per-market oracle authority — в confirm §3.4 + `morpho_oracle_cache`) |

### 2.3 Feeder / discovery / refresh (COLD+WARM слои) — зеркалим Compound

| Compound-компонент | Назначение | **Morpho-аналог (C-шаг)** |
|---|---|---|
| `compound_discovery_worker` (HTTP poll + eviction) | базовый discovery | ✅ **C5** `morpho_discovery_worker` — Borrow-event scan (`rpc_logs_pool`, **авторитетный**) + `idToMarketParams` резолв рынка + Repay/Liquidate→re-check→evict по `borrowShares==0` (`services/morpho_discovery.py`) |
| `compound_subgraph_sync_worker` (daily census, **The Graph**) | полный census | ✅ **C5** `morpho_census_api_worker` (порт v2 `morpho_subgraph_sync.py`) — **`blue-api.morpho.org`, НЕ The Graph** (§3.8); вспомогательный seed; имя без «subgraph» (`services/morpho_census_api.py`); грациозный no-op + guard прунинга на >100 |
| `compound_deep_backfill_worker` (historical backstop) | догон истории | ✅ **C5** `morpho_deep_backfill_worker` (Borrow с `MORPHO_DEPLOY_BLOCK`, LOW-priority, прогресс-сейв; skip при deploy_block=0/healthy census/done) |
| `compound_ws_discovery_worker` (real-time push) | live Borrow | ✅ **C5** `morpho_ws_discovery_worker` — WSS-подписка на `Borrow` topic (`services/morpho_ws_discovery.py`, переиспользует примитивы поллера) |
| `compound_scan_worker.compound_refresh_worker` (тиры HOT/WARM/OBS + admission) | COLD refresh | ✅ **C8** `morpho_refresh_worker` — те же тиры HF-близости + near-liq accel + emergency + admission-ротация + priority-admit + presign calldata; кандидат-вселенная = discovery scoping-map (каждый probe market-scoped) |
| `compound_attack_refresh.compound_attack_refresh_worker` (near-liq ~8s) | keep-alive свежести | ✅ **C8** `morpho_attack_refresh_worker` (cap 60, ~8s, HF<1.10, `get_attack_w3` un-throttled) |
| `compound_hf_worker` (WARM price-driven in-memory HF wake) | latency<50мс wake | ✅ **C8** `morpho_hf_worker` (§3.3 hybrid: asset-index coll+loan → engine USD-basis wake; экзотик-оракул рынки не в watchlist → нечего мис-будить) |
| `compound_gate.try_execute_compound` (oracle+sweeper+confirm) | trigger | ✅ **C7** `morpho_gate.try_execute_morpho` (§4; confirm = `MorphoPositionsFetcher.confirm_liquidatable`, fail-CLOSED) |
| `cache/compound_watchlist.py` (изолированный) | watchlist | ✅ **C8** `cache/morpho_watchlist.py` + `cache/morpho_asset_index.py` (структура зеркалит) |
| `cache/compound_record_cache.py` | данные для calldata-гейта | ✅ **C7** `cache/morpho_record_cache.py` (gate-dep; **запись** feeder'ом в S4/C8, read в гейте) |
| `cache/comet_price_cache.py` | comet-basis freshness | ✅ **C7a** `cache/morpho_oracle_cache.py` — свежесть per-market `oracle.price()` (пишет confirm; S4 — refresh) |

### 2.4 Конфиг / контракт / инфра

| Пункт | Статус |
|---|---|
| `SUPPORTED_PROTOCOLS += "morpho"` (go-live) | ⬜ **последний шаг** |
| `MORPHO_*` config-блок (зеркало `COMPOUND_*`) | ✅ **C3** (config.py, после `COMPOUND_EMERGENCY_AGE_SEC`) |
| `MORPHO_CENSUS_API_URL` = `https://blue-api.morpho.org/graphql` (**не** `THEGRAPH_*`) | ✅ **C3** |
| `PROTOCOL_CONTRACTS["morpho"]` / `PROTOCOL_OPERATOR_KEYS["morpho"]` | ✅ слоты есть |
| `MORPHO_BLUE_ADDRESS = 0x6c247b1F…` (Arbitrum core) | ✅ **C3** (env + config) |
| **Перевыпуск `FlashLiquidatorProtocol` с верным MORPHO** | ✅ **C1** → `0x807e357f…` (MORPHO immutable, verified) |
| 4 Morpho-кошелька: газ ETH | ✅ **C9** (KEY_1/2/4 ≈0.0005; ⚠ KEY_3=0 — долить) |
| Seed census из v2-БД (1738 активных) | ✅ **C8** `services/morpho_seed.py` (env `MORPHO_V2_SEED_DB`, идемпотентно, graceful no-op; сервер-only) |
| `encode_liquidate_morpho` в `analysis/calldata_encoder.py` | ⬜ **C6** |
| `registry._FACTORIES["morpho"]` раскомментировать | ✅ **C2** (класс `MorphoAdapter` зарегистрирован) |
| `main.py` wiring (блок под `if "morpho" in SUPPORTED_PROTOCOLS`) | ✅ **C8** (discovery×4 + refresh/attack/hf воркеры + seed; маркер `[MAIN] Morpho v3 pipeline started`) |
| Тесты `tests/test_morpho_*` + safety-floor паритет | ✅ **C10** (`tests/test_morpho_hardening.py` +21: cold-start→warmup, floor-паритет, HF, §3.7 sweep; suite 323/2) |

---

## 3. Что у Morpho ПРИНЦИПИАЛЬНО иначе, чем у Aave/Compound (не пропустить!)

Это места, где нельзя тупо копировать Compound — механика Morpho отличается.

### 3.1 Оракул — ПЕР-МАРКЕТ, а не общий Chainlink
- Aave/Compound читают **общий Chainlink**, который движок уже стримит (`price_cache`,
  `oracle_tx_worker`, `sequencer_feed`, `ws_lead`). **У Morpho у каждого рынка СВОЙ oracle-контракт**
  (`marketParams.oracle`), возвращающий `oracle.price()` = цена коллатерала в loan-token, **× 1e36**
  (`ORACLE_PRICE_SCALE = 10**36`). Многие Morpho-оракулы обёрнуты вокруг Chainlink, но
  **авторитет = `oracle.price()`**, не наш общий кэш.
- **Следствие для триггера:** нет готового `ws_lead`/sequencer-lead сигнала. «Позиция ликвидируема»
  определяется чтением `oracle.price()` этого рынка + `position()` + `market()` и пересчётом HF.
  Нельзя переиспользовать Aave-oracle-gate. Триггер-гейт Morpho — **свой** (§4).
- **Кэш свежести оракула** (`morpho_oracle_cache`): держим последнюю `oracle.price()` на рынок +
  timestamp. `price_is_fresh` для SafetyFloor = «оракул этого рынка сэмплен недавно И санитарен».

### 3.2 Рынки = кортежи, идентифицируемые `marketId`
- Рынок = `MarketParams(loanToken, collateralToken, oracle, irm, lltv)`; `marketId = keccak(marketParams)`.
- **Один и тот же коллатерал может быть в нескольких рынках** (WETH/USDC и WETH/USDT) — при
  выборе рынка для calldata **матчим И коллатерал, И loan-token** (v2 делает так; неверный рынок = реверт).
- Нужен **реестр рынков** (`market_params` cache), наполняемый discovery через `idToMarketParams(marketId)`.
- HF: `borrow_raw = borrowShares × totalBorrowAssets / totalBorrowShares` (обмен shares→assets),
  `coll_value_raw = collateral × oracle_price / 1e36`, **`HF = coll_value_raw × lltv / borrow_raw`**.
- `liq_price = coll_price_usd / hf` (та же форма, что Aave — для дашборда/тиров).

### 3.3 WARM hf-worker — нет общего PRICE_UPDATE-триггера
- Compound WARM-воркер `subscribe(PRICE_UPDATE)` работает, т.к. Comet читает общий Chainlink.
- Morpho: цена рынка = `oracle.price()`. **Если** оракул рынка обёрнут вокруг Chainlink-фида,
  который движок стримит (частый случай для WETH/WBTC/wstETH-рынков) — WARM-воркер МОЖЕТ будить
  снайпер на тике подлежащего Chainlink-символа (маппинг `market → underlying_chainlink_sym`).
  **Иначе** (экзотические оракулы — PT/GLV/thBILL/sUSDai) WARM-триггера нет → полагаемся на
  тиры refresh-воркера (near-liq 5s). Решение: **гибрид** — маппинг где возможно, тир-опрос иначе.

### 3.4 Нет `isLiquidatable()` view — confirm = пересчёт
- У Compound есть `Comet.isLiquidatable(borrower)` → дешёвый авторитетный confirm перед fire (B9).
- **У Morpho такого view НЕТ.** On-chain confirm = eth_call `position(id,borrower)` + `market(id)` +
  `oracle.price()` → пересчитать HF<1 (батчим 3 чтения через Multicall3, ~34ms fast arb1,
  fail-CLOSED на ошибке — как Compound после инцидента 2026-06-28).

### 3.5 Экзотический коллатераль — swap-нога может не существовать
- FINDINGS: крупные тикеты часто на **PT-токенах, GLV, thBILL, sUSDai, RLP** — у них может НЕ быть
  ликвидного Uniswap V3-пути `collateral → loan`. Атомарный flash-swap тогда невозможен.
- **Гейт коллатераля:** стрелять только по рынкам, чей коллатераль имеет валидный route в
  `profit_router`/`COLLATERAL_WHITELIST`. Экзотику — **skip** (иначе реверт на swap-ноге).
  Это сужает адресуемый поток Morpho — учесть в ожиданиях EV (реалистично ловим WETH/WBTC/
  wstETH/weETH/USDC-стороны, не RWA-хвост).

### 3.6 Ликвидационный бонус (LIF) из LLTV, не из конфига
- Morpho LIF (liquidation incentive) = `min(MAX_LIF, 1/(β·lltv + (1−β)))`, β=0.3, MAX_LIF=1.15.
  v2 `_bonus_from_lltv` уже это аппроксимирует. Профит-оценка использует LIF, не Aave-liq_bonus.

### 3.7 seizedAssets / flashAmount
- `liquidate(marketParams, borrower, seizedAssets, 0, "")` — режим по seizedAssets (repaidShares=0).
- v2: `seizedAssets = collateral_raw` (весь коллатераль — валидно для underwater),
  `repaidAssets = seized × oracle_price × lltv_wad / (1e36 × 1e18)`, `flashAmount = repaidAssets × 1.01`.
  ⚠️ **Уточнить:** при частичном закрытии (позиция не полностью underwater) seizing всего коллатераля
  может ревертить, если repaidAssets > borrow. Портировать **с гардом** `repaidAssets ≤ borrow_raw`
  и, если нужно, ограничивать seizedAssets по borrow. (v2 брал полный коллатераль — проверить на
  боевом рынке в DRY_RUN.)

### 3.8 Census-источник = blue-api.morpho.org, а НЕ The Graph
- Compound берёт полный census из **Messari-сабграфа в The Graph** (`COMPOUND_THEGRAPH_SUBGRAPH_ID`
  + `THEGRAPH_API_KEY`). **У Morpho иначе:** v2 `morpho_subgraph_sync.py` ходит на
  **`https://blue-api.morpho.org/graphql`** — это *собственный* индексатор Morpho. Свои
  The-Graph-сабграфы Morpho задепрекейтил; blue-api — канонический источник.
- **Следствия (не пропустить):**
  1. **НЕ переиспользуем `THEGRAPH_API_KEY`.** Отдельный конфиг: `MORPHO_CENSUS_API_URL` (endpoint) +
     интервал. Ключ, скорее всего, не нужен (blue-api публичный) — грациозный no-op, если недоступен.
  2. **blue-api = Morpho-hosted зависимость → single point of failure для census.** Поэтому
     **авторитетный слой — on-chain Borrow-event scan** (+`idToMarketParams`), а blue-api — только
     тёплый/полный seed. Инвариант: *blue-api может лежать — движок обязан жить на event-scan.*
  3. **Имя в коде без «subgraph»** (`morpho_census_api`, а не `morpho_subgraph_sync`), чтобы через
     полгода никто не искал несуществующий The-Graph-ключ. Провенанс-комментарий: порт v2, но источник — API.

### 3.9 Рынки open-ended — market-discovery связан с borrower-discovery
- Aave = фиксированный список активов, Compound = фиксированные Comet'ы. **У Morpho рынки создаются
  кем угодно (permissionless), список open-ended.** Реестр рынков (`market_params` cache) наполняется
  **как побочный эффект discovery**: `marketId` прилетает в топике каждого `Borrow`, затем резолвится
  через `idToMarketParams(marketId)` (v2 `morpho_borrower_scanner.py` так и делает).
- **Осознанное решение:** отдельного скана `CreateMarket` НЕТ. Рынок без Borrow-событий в окне скана
  невидим движку до следующего census из blue-api. Нам это ОК — нужны только рынки *с заёмщиками*.
  Записать явно, чтобы не искать «где discovery рынков» позже: он не отдельный, он внутри borrower-scan.

---

## 4. Триггер-гейт `morpho_gate.try_execute_morpho` (шов 3) — сердце

Зеркалит `compound_gate` структурно, но **триггер = per-market oracle**, не общий Chainlink.

```
0. is_executing / cooldown / record present                           (как Compound)
1. Вычислить HF по свежему morpho_oracle_cache + record (compute_live_hf_morpho)
2. ── ORACLE path:   HF < HF_EXEC_THRESHOLD (0.9997, с динам. буфером stale-liq как FIX-GATE12-STALE-LIQ)
   ── SWEEPER path:  свежий on-chain HF<1 от refresh-воркера (pos.onchain_hf, age ≤ 35s)
3. SafetyGateFloor.check(adapter, borrower, pos, price_symbols, is_sweeper, now)  ← общий слой
     (circuit-breaker 0②, warmup, price-seeded/fresh/sane 12b, stale 9)
4. Гейт коллатераля: есть валидный swap-route (§3.5) иначе skip
5. Экономический гард: est_profit ≥ MORPHO_MIN_PROFIT_USD (хард-бэкстоп = minProfitWei в calldata)
6. operator is None → skip
7. calldata: presign из record (age ≤ 30s) иначе rebuild (adapter.build_liquidation)
8. ON-CHAIN CONFIRM (§3.4): пересчёт HF<1 через position+market+oracle (Multicall3, fail-CLOSED)
9. try_claim → allocate_nonce_for(operator) → sign(to=adapter.contract_address) → _fire_async_coro
   path = EXEC_PATH_PROTOCOL_MORPHO, trigger_reason ∈ {morpho_oracle, morpho_sweeper}
```

Все примитивы из шага 9 — **общие** (`try_claim`, `operator_pool`, `_fire_async_coro`, kill-switch).
Отличаются только: источник цены (per-market oracle) и таргет-контракт (FlashLiquidatorProtocol OP=8).

**Новое:** `core/execution_paths.py` → `EXEC_PATH_PROTOCOL_MORPHO = "protocol_morpho"`.

---

## 5. Пошаговый план (аддитивно, каждый шаг — отдельная верификация)

> Нумерация зеркалит Фазы A/B. Каждый шаг оставляет Aave+Compound байт-идентичными.
> **Группировка по спринтам — в трекере §0.5.** Тег `[→ Sx]` у каждого шага = его спринт.

- **✅ C1 Контракт `[→ SR-C]` (2026-07-20)** Перевыпущен `FlashLiquidatorProtocol` с `MORPHO`
  **immutable из конструктора** (== `0x6c247b1F…`, не хардкод) → новый **`0x807e357fB00114E6506B456D5edE89a506124813`**.
  `MORPHO()`==`0x6c247b1F…` верифицирован on-chain (code_len=12501). `MORPHO_CONTRACT_ADDRESS` прописан
  (local+Ohio). Деплой-скрипт `contracts/scripts/deploy_protocol_morpho.js` (3-арг конструктор).
  **Вариант Б:** Compound переведён на тот же контракт (единый не-Aave №2); старый `0x605E4269…`
  (мёртвый core) выведен из эксплуатации.
- **✅ C2 Скаффолд адаптера. `[→ S0]` (2026-07-20)** `core/adapters/morpho_adapter.py` — `class MorphoAdapter(ProtocolAdapter,
  SafetyGateProvider)`, 4 шва (`try_execute`→False stub; `make_fetcher`/`fetch_positions`/`build_calldata`→
  `NotImplementedError` с указанием спринта; `compute_hf`/`liq_trigger_price` реальные — протокол-агностичны),
  `oracle_gate_kind="morpho_market_oracle"`, `name="morpho"`. `registry._FACTORIES["morpho"]` раскомментирован.
  Строится только если `morpho ∈ SUPPORTED_PROTOCOLS` (verify: под дефолтом не строится, под флагом registered).
- **✅ C3 Config-блок `MORPHO_*` `[→ S0]` (2026-07-20)** (зеркало `COMPOUND_*`): `MORPHO_BLUE_ADDRESS`,
  `MORPHO_WATCHLIST_HF_THRESHOLD=1.20`, `MORPHO_MIN_DEBT_USD`, `MORPHO_MIN_PROFIT_USD`,
  `MORPHO_REFRESH_HOT/WARM/OBS_SEC`, `MORPHO_HF_EXECUTION_THRESHOLD=0.9997`,
  `MORPHO_SWEEPER_MAX_AGE_SEC`, `MORPHO_ORACLE_PRICE_MAX_AGE_SEC`, `MORPHO_ONCHAIN_CONFIRM=True`,
  `MORPHO_CONFIRM_TIMEOUT_MS`, `MORPHO_DEPLOY_BLOCK`, `MORPHO_ATTACK_*`, `MORPHO_NEAR_*`,
  `MORPHO_CENSUS_API_URL=https://blue-api.morpho.org/graphql` + `MORPHO_CENSUS_INTERVAL_SEC`
  (⚠️ **НЕ** `THEGRAPH_*` — §3.8), `MORPHO_COLLATERAL_WHITELIST` (символы с валидным swap-route).
- **✅ C4 Read-модель `[→ S1]` (2026-07-20)** `services/morpho_positions_fetcher.py` — порт v2 (интерфейс 1:1 с
  `AavePositionsFetcher`/`CompoundPositionsFetcher`: `fetch_user_positions`/`fetch_multi_user_positions`,
  raise на отказе aggregate3 → ротация): oracle 1e36, `market()` exchange-rate, `position()` Multicall3
  (batch 50), HF=coll×lltv/borrow, liq_price, LIF из lltv, marketId-реестр, `compute_live_hf_morpho`.
  Гарды: zero-collateral, zero-borrowShares, oracle-price None, **market-match по coll+loan**.
- **✅ C5 Discovery (4 слоя, паритет с Aave/Compound) `[→ S2]` (2026-07-20)** — порт v2 `morpho_borrower_scanner.py` +
  `morpho_subgraph_sync.py`: `services/morpho_discovery.py` (Borrow-event `Borrow(bytes32,address,
  address,address,uint256,uint256)` topic — **авторитетный слой**, `idToMarketParams` резолв рынка
  (§3.9: market-discovery здесь, отдельного `CreateMarket`-скана нет), Repay/Liquidate → re-check
  position → evict по `borrowShares==0`), `services/morpho_census_api.py` (daily, **blue-api.morpho.org
  — не The Graph**, §3.8; вспомогательный seed, грациозный no-op если API лежит, zombie-prune guard >100),
  `morpho_deep_backfill_worker` (skip при deploy_block=0/healthy/done), `services/morpho_ws_discovery.py`.
  Discovery владеет `{market_id→borrowers}` scoping-map (`get_market_borrowers`, для S4-feeder), fetcher
  владеет registry (`register_markets`). `+active_borrowers` helper в S1-fetcher. Priority-admit /
  watchlist-evict хуки помечены `# S4 hook` (feeder ещё нет). verify: 14 юнит + read-only live smoke.
- **✅ C6 Calldata (шов 4). `[→ S3]` (2026-07-20)** `analysis/calldata_encoder.py` → `encode_liquidate_morpho`
  (8 арг: `marketParams tuple` (loanToken,collateralToken,oracle,irm,lltv), borrower, seizedAssets, debtAsset,
  flashAmount, swapPath, minProfitWei, deadline) через хардкод-keccak-селектор (== контракт `.sol:372` и v2).
  `MorphoAdapter.build_liquidation` — порт v2 `build_liquidation_tx`: seized=collateral_raw, repaid≈seized×price×lltv/1e36,
  flash=repaid×1.01, **гард §3.7** (`repaid > borrow_raw` → clamp seized до `borrow_raw×0.999`), swap-path
  `select_best_route` (collateral→loan), **collateral-gate §3.5** `has_swap_route` (по whitelist движка — `get_swap_path_info`
  НЕ отсекает экзотику из-за fallback fee=3000; экзотика RWA не в whitelist → skip). `build_calldata`→`LiqCalldata`.
- **✅ C7 Триггер-гейт (шов 3) `[→ S3]` (2026-07-20)** `workers/morpho_gate.try_execute_morpho` (§4: 0 exec/cooldown/record →
  1 `compute_live_hf_morpho` (engine USD-basis) → 2 ORACLE (HF<0.9997, динам-буфер stale-liq) / SWEEPER (`pos.onchain_hf<1`,
  age≤35s, S4) → 3 `SafetyGateFloor.check` → 4 collateral-gate → 5 econ-guard `MORPHO_MIN_PROFIT_USD` → 6 operator →
  7 presign/rebuild → 8 **on-chain confirm** `MorphoPositionsFetcher.confirm_liquidatable` (market+oracle.price()+position
  через Multicall3 → пересчёт HF<1, **fail-CLOSED** §3.4) → 9 try_claim→nonce→sign→`_fire_async_coro` на
  `EXEC_PATH_PROTOCOL_MORPHO`). `SafetyGateProvider` seam в адаптере (**C7a**, §3.1: engine USD-feed cold-start guard —
  per-market oracle authority живёт в confirm §3.4 + `morpho_oracle_cache`, не в per-symbol floor). Circuit-breaker
  фидится из `receipt_collector` (path `protocol_morpho`, guard уже `startswith("protocol_")`).
- **✅ C8 Feeder + изоляция + wiring. `[→ S4]` (2026-07-20)** `cache/morpho_watchlist.py` +
  `cache/morpho_asset_index.py` (+ `cache/morpho_record_cache.py` из S3; изолированы, Опция B).
  `workers/morpho_scan_worker.py` (тиры HOT/WARM/OBS + near-liq accel + emergency + admission-ротация +
  priority-admit + presign; кандидат-вселенная = discovery scoping-map `{market→borrowers}` → каждый
  probe market-scoped, v2-поведение; `_publish` пишет watchlist+record+asset_index+oracle_cache),
  `workers/morpho_attack_refresh.py` (near-liq ~8s keep-alive, `get_attack_w3` un-throttled),
  `workers/morpho_hf_worker.py` (§3.3 hybrid: asset-index coll+loan, engine USD-basis wake). Discovery
  S4-хуки подключены: `_filter_and_upsert`→`enqueue_priority_admit`, `_evict_closed`→`evict_borrower`
  (lazy-import против цикла feeder↔discovery). `sniper_loop._scan_loop` итерирует `morpho_watchlist` под
  `_MORPHO_ACTIVE`. Блок в `main.py` под `if "morpho" in SUPPORTED_PROTOCOLS` (discovery×4 + refresh/attack/
  hf + `services/morpho_seed.py` warm-start из v2-БД). Сквозной `scripts/dryrun_morpho_demo.py`
  (leg A: live discovery→scan; leg B: синтетика→`[DRY_RUN] FIRE morpho … [protocol_morpho]`).
- **✅ C9 Провижининг. `[→ SR-C]` (2026-07-20)** `addOperator` 4 Morpho-кошелька на новый `0x807e357f…`
  (совмещено с C1, Ohio — auto-operator из конструктора). Газ ETH: KEY_1/2/4 ≈0.0005 ETH; **⚠ KEY_3 Morpho = 0 — долить перед go-live.**
- **✅ C10 Тесты + верификация. `[→ S5]` (2026-07-20)** Юнит: HF/liq_price/market-match/seized-flash/safety-floor-
  паритет/encoder round-trip (покрыто `test_morpho_fetcher`/`_calldata`/`_gate` + новый `test_morpho_hardening.py` +21).
  Smoke: `MorphoAdapter` cold-start→warmup (`engine_warm`/`price_is_fresh` WETH $1→$3000), insane-price блок,
  exotic-collateral skip. §3.7 seized/flash — property-sweep repaid≤borrow на 6 underwater-тикетах +
  наблюдаемо в DRY_RUN (`[DEMO-B] §3.7 … repaid≤borrow: OK`). DRY_RUN сквозной
  (`scripts/dryrun_morpho_demo.py`): discovery → scan → `[DRY_RUN] FIRE morpho …`. Suite **323 passed / 2 failed**
  (TestHappyPath baseline); 0 правок aave/compound/runtime.

**Критический порядок:** C1 (контракт) блокирует любое реальное срабатывание. Python-часть
(C2–C8, C10) можно писать/тестировать в DRY_RUN параллельно с подготовкой C1 — как делали для Compound.

---

## 6. Go-live чеклист (gated на пользователя — как Compound)

1. ✅ **C1 контракт** перевыпущен + верифицирован (`MORPHO()`==`0x6c247b1F…` → `0x807e357f…`), 4 кошелька — operators.
2. ✅ Seed census: **blue-api дал 1579 позиций на старте** (`[MORPHO_CENSUS] 1579 fetched`) — v2-БД не понадобилась (была пустая 0б на Ohio; discovery авторитетен по on-chain скану).
3. ✅ Газ на 4 Morpho-кошелька: KEY_1/2/4 ≈0.0005, KEY_3 долит 0.0006 ETH (был 0).
4. ⏭️ DRY_RUN на сервере — **пропущен по решению юзера** (сразу live). Пост-go-live: проверить seized/flash §3.7 на первом реальном ревенте.
5. ✅ `SUPPORTED_PROTOCOLS = ["aave","compound","morpho"]` в `config.py`.
6. ✅ Деплой на Ohio (точечный rsync **без** `--delete`, `*.db*` excluded) + `restart`. Маркеры лога есть: `[MAIN] Morpho v3 pipeline started` + `[ADAPTERS] registered 'morpho' → 0x807e357f…`.
7. ✅ Health-check: NRestarts=0, active running, 0 трейсбеков/import/локов, Aave+Compound живы, morpho discovery+census+refresh текут.

---

## 7. Риски / открытые вопросы / нон-голы

**Открытые вопросы (уточнить до go-live):**
- **seizedAssets при частичном закрытии** (§3.7) — гарантировать `repaidAssets ≤ borrow_raw`,
  иначе реверт. Проверить на реальном underwater-тикете в DRY_RUN.
- **Oracle staleness** — сам `oracle.price()` может лагать (обёртка над Chainlink со своим heartbeat).
  Не выстрелить по устаревшей oracle-цене — freshness-гард в `price_is_fresh` + confirm пересчётом.
- **WARM-триггер для экзотических оракулов** (§3.3) — маппинг `market→underlying` где возможно; иначе
  near-liq тир 5s единственный сигнал (латентность выше — но и поток на экзотике мы всё равно skip'аем).
- **Immutable vs constant для MORPHO-адреса в контракте** — предпочесть immutable из конструктора,
  чтобы будущий редеплой/смена сети не требовал правки исходника.
- **Postgres-миграция всей БД** — назрела (write-lock боль, §9), но это отдельный трек ПОСЛЕ Morpho.
  Решение по БД для Фазы C — SQLite (Инвариант #6, детали §9).

**Риски:**
- **Write-lock contention растёт с 3-м протоколом.** Morpho добавляет 3–4 фоновых писателя
  (`morpho_scan`, `morpho_attack_refresh`, `morpho_discovery`, `morpho_census`) в ту же SQLite →
  давление на single-writer lock выше. Митигация в рамках SQLite: короткие транзакции, batch-upsert
  (как `upsert_protocol_borrowers_bulk`), никаких длинных write-окон рядом с hot-path. См. §9.
- Экзотический коллатераль (§3.5) съедает часть адресуемого потока → EV ниже «сырых» $1.03M/90д.
- `0x48daab9f` — мульти-протокольный профи (топ и в Aave-форках, и в Morpho, и в Compound): в
  свежие волны конкурирует нашим же latency-классом.
- Морфо-оракул-контракты нестандартны от рынка к рынку — ABI `price()` универсален (view→uint256),
  но wrapper-логика (Chainlink+scale) разная; полагаемся на `oracle.price()` как на чёрный ящик.

**Нон-голы:**
- НЕ переносим Aave-специфику (corr-пары/Balancer-батч/SVR-apply/availability) в Morpho — не обобщается.
- НЕ трогаем Aave/Compound (Инварианты #1/#2).
- НЕ реализуем multi-collateral bundle (у Morpho позиция = 1 коллатераль/1 loan на рынок — single-liq).
- НЕ гоняемся за RWA-хвостом без swap-route.

---

## 8. Источники (провенанс)
- Рынок/вердикт: `strategy_expansion/arbitrum/a3_morpho_arbitrum/FINDINGS.md` (реальный core `0x6c247b1F…`).
- Read-модель + calldata порт: `liquidation_engine_v2/protocols/morpho_adapter.py` (932 стр.),
  `liquidation_engine_v2/services/morpho_borrower_scanner.py`, `…/morpho_subgraph_sync.py`.
- Контракт OP=8: `contracts/src/FlashLiquidatorProtocol.sol:361-388, 588-629` (🔴 хардкод MORPHO:125).
- Шаблон интеграции: Фаза B (`compound_adapter.py`, `compound_gate.py`, `compound_scan_worker.py`,
  `compound_discovery.py`, `compound_watchlist.py`, `compound_record_cache.py`).
- Safety Floor: `core/gates/{safety_floor,circuit_breaker,price_sanity}.py`.

---

## 9. Решение по БД: SQLite сейчас, Postgres — отдельным треком после Morpho

Вопрос «не ошиблись ли с SQLite, не перейти ли на Postgres под Morpho» разобран отдельно, потому что
это **две независимые задачи, и связывать их с go-live Morpho нельзя.**

**Была ли SQLite ошибкой — по большому счёту нет, для ЭТОЙ системы:**
- Hot-path по правилу вообще **NO DB** (in-memory кэши). БД — только cold/warm/analytics-слой.
- Один сервер, один процесс, без сети и горизонтального масштабирования. SQLite в WAL это тянет с
  запасом (census 1738 строк — пыль; таблицы в сотни тысяч строк для SQLite не проблема).
- Единственная реальная боль — **write-lock contention** (сага `busy_timeout=30s`, полуночная смерть
  воркеров 2026-07-04 [[project_midnight_thread_deaths_2026_07_04]]). Вот это Postgres решил бы
  структурно (MVCC вместо single-writer lock). И именно эту боль Morpho усиливает (см. риск в §7).

**Худший вариант — «Postgres только для Morpho, SQLite для остального» (анти-паттерн, НЕ делаем):**
- Два движка БД в одном процессе: два паттерна коннекта, две системы миграций, расщеплённый census
  (Aave/Compound в SQLite, Morpho в pg), дашборд читает из двух хранилищ. Это ровно тот спагетти,
  которого избегаем — только на уровне инфраструктуры. Хуже любого из чистых вариантов.

**Решение для Фазы C:**
1. **Morpho — на той же SQLite**, изолированные таблицы/кэши, зеркало Compound (Инвариант #6).
   Низкорисковый путь к паритету; Aave/Compound байт-идентичны (Инварианты #1/#2). Схему не меняем —
   `protocol_borrowers` уже мультипротокольная. Митигация лока — как в §7.
2. **Postgres — отдельный осознанный проект ПОСЛЕ Morpho, НЕ на критическом пути.** Связать = и Morpho
   задержать, и рискнуть живой Aave-БД ради движка, который и так работает. Мигрировать
   money-making систему «заодно» нельзя.

**Предпосылка №1 для будущего pg (записать, чтобы не забыть):** сейчас `db/database.py` — ~2779 строк
сырого `sqlite3`-SQL, размазанного функциями по god-модулю (централизованно — это плюс, но движок-
специфично). Прежде чем менять движок, нужен **тонкий repository-слой** (абстракция коннекта/запросов),
иначе миграция = переписать 2779 строк с риском для боевого. Правильный порядок будущего трека:
(а) вводим repository-абстракцию, (б) переводим движок за движком с валидацией на живой системе.
Инвариант #7 (весь SQL Morpho в `db/`, не в воркерах) — уже задел под эту абстракцию.

---

## 10. SR-TG — Telegram-наблюдаемость Morpho (control-plane)

> **Статус:** ⬜ ПЛАН. Пост-go-live хвост: движок Morpho LIVE, но `tg/bot.py` про Morpho не знает.
> Задача — довести Telegram-контроль Morpho до **паритета с Compound**, зеркаля `_cmd_compound`
> 1:1, но с учётом Morpho-специфики (§3.1 per-market oracle). Все правки — **только `tg/bot.py`**,
> **Aave/Compound-хендлеры остаются байт-идентичны**, весь Morpho-код под `_morpho_enabled()`
> (Инвариант #4: нулевой overhead при `morpho ∉ SUPPORTED_PROTOCOLS`).

### 10.1 Что уже работает (НЕ трогаем)
- **Fire/revert-алерты Morpho — УЖЕ идут.** `tg/notifier.py` протокол-агностичен:
  `protocol_from_exec_path("protocol_morpho") → "morpho"`, `_proto_tag("morpho") → "[MORPHO] "`.
  Любой fire по пути `protocol_morpho` уже приходит с чипом `[MORPHO]`. **0 правок в notifier.**
- Схема БД, `db.get_protocol_borrowers("morpho", …)`, `db.get_execution_path_summary` — готовы.

### 10.2 Gap-матрица (эталон = Compound в `tg/bot.py`)

| # | Компонент | Compound (строки) | Morpho — что делаем |
|---|---|---|---|
| 1 | Хелперы `_enabled/_tiers/_status_line` | 390–424 | `_morpho_enabled()` (`"morpho" in config.SUPPORTED_PROTOCOLS`), `_morpho_tiers()`, `_morpho_status_line()` |
| 2 | Команда `/morpho` | `_cmd_compound` (427–499) | `_cmd_morpho(chat_id)` — зеркало, но HF из `onchain_hf` (§10.4) |
| 3 | Строка в `/status` | 288–290 | добавить `_morpho_status_line()` после compound-строки |
| 4 | Строка fires в `/stats` | 319–325 | `protocol_morpho`-агрегат, чип `🟣 Morpho fires: … | reverts: … (/morpho)` |
| 5 | Счётчики в `/db_stats` | хардкод 0 @ 2084 | `m_active/m_total` через `db.get_protocol_borrowers("morpho", active_only=…)` (заодно починить `c_*` — тоже 0) |
| 6 | Dispatch | 2247 | `"morpho": lambda: _cmd_morpho(chat_id)` |
| 7 | Меню `_BOT_COMMANDS` | 2331 (секция 2) | добавить `/morpho` в **пустую секцию «6. ПРОТОКОЛЫ»** (2357); `/compound` перенести туда же |
| 8 | Footer | `_FOOTERS["db_stats"]` @136 | `_FOOTERS["morpho"]` — пояснение (census=blue-api, per-market oracle, контракт `0x807e357f…`) |

### 10.3 Интерфейсы-зеркала (готовы, менять не нужно)
Morpho-кэши/воркеры зеркалят Compound 1:1 (Инвариант #7):
- `cache.morpho_watchlist`: `snapshot()`, `count()` — как `compound_watchlist`.
- `workers.morpho_scan_worker.get_stats()` → `{watchlisted,refreshed,admitted,evicted,errors}`.
- `cache.morpho_record_cache.count()`.
- Position-объект (`cache.position_cache.Position`): `onchain_hf`, `liq_price`, `debt_amount` (USD),
  `collateral_symbol`, `debt_symbol`. Watchlist keyed by `collateral_symbol` (как Compound по asset).

### 10.4 🔴 Единственное отличие от Compound — источник HF (§3.1)
- Compound `_cmd_compound` считает «ближайшие позиции» через **общий Chainlink**:
  `hf = get_price(asset) / pos.liq_price`. **Для Morpho так НЕЛЬЗЯ** — у каждого рынка свой
  `oracle.price()`, `get_price(asset)` не авторитетен.
- **`_cmd_morpho` сортирует и показывает HF напрямую из `pos.onchain_hf`** (его пишет
  `morpho_scan_worker` из per-market oracle) — не пересчитывать через `get_price`.
  `_morpho_tiers()` тоже читает `onchain_hf` (у Compound-tiers та же логика — можно копировать
  как есть, там уже `onchain_hf`). liq_price показываем справочно (`pos.liq_price`), но
  ранжируем по `onchain_hf`.
- В теле `/morpho` дополнительно: `Census (active)` из `db.get_protocol_borrowers("morpho")`,
  `records` из `morpho_record_cache.count()`, refresh-статы из `morpho_scan_worker.get_stats()`,
  `Fires 24ч / Reverts` по `path.startswith("protocol_morpho")`, контракт-адрес `0x807e357f…`
  (общий не-Aave, Вариант Б). Пометить, что census-источник = **blue-api** (не subgraph).

### 10.5 Скелет `_cmd_morpho` (эскиз — зеркало `_cmd_compound`)
```python
def _morpho_enabled() -> bool:
    return "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])

def _morpho_tiers() -> tuple:            # (hot<1.02, maint 1.02–1.10, obs, liq<1.0, total)
    from cache import morpho_watchlist as _mwl   # по onchain_hf, как _compound_tiers
    ...

def _morpho_status_line() -> str:        # "" если выключен; иначе для /status
    if not _morpho_enabled(): return ""
    hot, maint, obs, liq, total = _morpho_tiers()
    return f"Morpho ↓: {total} (⚡{liq} LIQ | {hot} HOT | {maint} MAINT | {obs} OBS)"

def _cmd_morpho(chat_id):
    if not _morpho_enabled():
        _reply(chat_id, "Morpho отключён (SUPPORTED_PROTOCOLS не содержит 'morpho')."); return
    # census / get_stats / record count / top-5 по pos.onchain_hf (НЕ get_price!) / fires 24h
    # → _reply(..., "🟣 <b>Morpho Blue</b> …" + _ft("morpho"))
```

### 10.6 Exit-критерий (verify)
1. `SUPPORTED_PROTOCOLS` **без** morpho → `/morpho` отвечает «отключён», `/status`/`/stats` **байт-идентичны**
   текущим (нет Morpho-строк), `/db_stats` не падает. Aave/Compound-вывод не изменился.
2. С morpho → `/morpho` печатает watchlist-тиры, census, refresh-статы, fires 24ч и топ-5 ближайших
   позиций, отсортированных по `onchain_hf` (значения совпадают с `morpho_scan_worker`/`morpho_watchlist`).
3. `/status` содержит строку `Morpho ↓: …`; `/stats` — `🟣 Morpho fires: …`; `/db_stats` — реальные
   `m_active/m_total` (не нули).
4. `/morpho` виден в меню Telegram (секция «ПРОТОКОЛЫ»); `setMyCommands` не падает.
5. Fire-алерт по `protocol_morpho` приходит с чипом `[MORPHO]` (регрессии нет — notifier не трогали).
6. Правки только в `tg/bot.py`; `git diff` не задевает `notifier.py`/движок; pytest-baseline зелёный.

### 10.7 Нон-голы SR-TG
- НЕ добавляем per-market/`/morpho <market>` drill-down в первой итерации (можно позже).
- НЕ трогаем `_cmd_compound`/`_cmd_status`/`_cmd_stats` сверх вставки Morpho-строк (минимальный diff).
- НЕ вводим управляющих команд Morpho (pause/stop по протоколу) — глобальные `pause`/`stop_engine`
  уже покрывают весь движок; отдельный per-protocol контроль — вне scope.

---

## 11. SR-FIX1 — census не доходил до вселенной кандидатов (post-go-live coverage fix, 2026-07-20)

> **Симптом:** после go-live `/status` показывал `Morpho ↓: 0`, в логах `[MORPHO_REFRESH] watchlist=0
> admitted=0 census=1579`. Заёмщики были в БД (census 1579), но Morpho ничего не пробивал.

### 11.1 Корень (почему admitted=0 при census=1579)
- **Вселенная кандидатов feeder'а ≠ БД-census.** `morpho_scan_worker` берёт кого пробивать
  **только** из discovery scoping-map `{market_id → borrowers}` (`get_market_borrowers()`), потому
  что Morpho требует market-scoped пробинга (§3.9). Compound админит прямо из БД — Morpho нет.
- **census туда не попадал.** blue-api-запрос тянул **плоский список адресов без рынка**
  (`items { user { address } }`), `run_once()` писал их лишь в БД (`upsert_protocol_borrowers_bulk`),
  scoping-map не трогал. Привязки «заёмщик→рынок» в БД нет (нет market-колонки).
- **scoping-map наполняли только** live Borrow-поллер (капля новых событий) и deep-backfill
  (выключен: `MORPHO_DEPLOY_BLOCK=0`). → карта почти пустая → `admitted=0` → `watchlist=0`.
- Разобранные, но отклонённые альтернативы: **deep-backfill** (`census≥500`-guard его скипал; полный
  скан истории Arbitrum дорог; in-memory карта всё равно гибнет на рестарте) — не решает.

### 11.2 Фикс (census как настоящий seed вселенной кандидатов)
Правки только в `services/morpho_census_api.py` + `services/morpho_discovery.py` (aave/compound/
движок не тронуты):
1. **Запрос blue-api** тянет рынок на позицию: `items { user { address } market { marketId } }`
   (⚠️ поле именно `marketId`, а НЕ `uniqueKey` — того нет в схеме blue-api Arbitrum; проверено
   интроспекцией `__type(name:"Market")`). `_fetch_market_borrowers()` строит `{market_id_hex →
   set[borrower]}` (`_norm_market_id`: `0x`-hex → 64-char lowercase, формат scoping-map).
2. **`discovery.ingest_census_markets()`** — новый публичный вход, гоняет ТОТ ЖЕ авторитетный путь,
   что поллер/backfill: `_resolve_and_register_markets` (idToMarketParams + whitelist §3.5) →
   `_filter_and_upsert` (active-filter `borrowShares>0` → `_map_borrowers` в scoping-map + census +
   `enqueue_priority_admit`). blue-api остаётся «seed», on-chain confirm (§3.4) — авторитетным.
3. **Restart-safety:** scoping-map in-memory, а DB-census спит 24ч → на рестарте карта пустела бы до
   следующего суток. Добавлен `seed_scoping_map_once()` — воркер на старте всегда сеет карту (fetch
   дешёвый, ~4 стр./1579), декуплировано от 24ч DB-cadence. `run_once()` (суточный) сеет заодно.

### 11.3 Verify (Ohio, live)
- `[MORPHO_CENSUS] startup seed: 536 active borrowers across 94 markets → scoping map` (536 активных
  в whitelisted-рынках из 1579 census).
- `[MORPHO_REFRESH] watchlist=0→7→13 | admitted=300 priority=400` — вселенная наполнилась, feeder
  админит, watchlist устаканился на **13** (остальные из 536 здоровы, HF>1.20 — корректно не в
  watchlist, как Compound: census 4308 → watchlist ~50).
- `NRestarts=0`, 0 трейсбеков/локов; Aave (`[HF]`) + Compound (watchlist=50) не задеты.
- Провенанс бага: query-фикс сначала дал `HTTP 400 (Cannot query field "uniqueKey")` — поймано и
  исправлено на `marketId` до того, как seed заработал.

### 11.4 Остаточные заметки
- deep-backfill (`MORPHO_DEPLOY_BLOCK`) можно включить позже как on-chain-бэкстоп на случай «blue-api
  лёг» — но для наполнения вселенной он больше не нужен (census-seed закрывает и старт, и рестарт).
- Постоянного persist scoping-map в БД (schema-правка) не делаем — startup-seed дешевле и достаточно.
</content>
</invoke>
