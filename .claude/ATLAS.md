# Atlas / FastLane / Chainlink SVR — всё, что мы знаем

**Обновлён:** 2026-07-19 (создан по итогам разбора фантомного краша 07-18)
**Источники:** `liquidator_market_analysis/arbitrum/aave_v3/` (ATLAS_ARCHITECTURE.md, FINDINGS.md, scripts/), `dashboard/collector/config.py`, `liquidation_engine_v3/workers/svr_apply_scheduler.py`, memory `project_atlas_net_economics`, форензика кейсов 2026-06-14/16, 693 ликвидации / 30+ акторов.

---

## TL;DR

- **Atlas ≠ конкурент-серчер.** Это аукционный слой **Chainlink SVR** (Smart Value Recapture) — официальное OEV-решение Chainlink. Chainlink купил Atlas by FastLane в январе 2026.
- Победитель аукциона **атомарно в одной tx**: обновляет SVR-оракул (досрочный unlock) + ликвидирует. Наш reactive-пайплайн **структурно не может его опередить** — цена, по которой он стреляет, публикуется в его же транзакции.
- 🔴🔴 **14.11.2026 — ПЕРЕЗАМЕР Base (Morpho, ставка из `SolverTxResult`, премия из `MORPHO_MISSED` прода): вердикт «не входить» УСТАРЕЛ.** 12.11 00:00–13.11 20:24 (44 ч): премия $1.67M, ставки 84.2% → солверам $263k ДО проскальзывания (0x9cBb82b9 $208k из $1.27M, 16.4%). Ночь 13→14.11: $684k, ставки 78.8% → $145k (0xD12810B1 в cbBTC 16195: ставка 57.8% от $207k → $87.6k; обычный раунд 3–15%). Активных солверов 5–11. Проскальзывание не мерили (форк 16195 после продаж Atlas: пул на 2.4% ниже оракула). Скрипт — `bids.py` из сессии 14.11 (SolverTxResult `0x94e79da3…`, word1 = bidAmount, word3 = success). Следующий шаг — замер чистой маржи солверов по их свопам и проверка доступа к SVR bid endpoint.
- 🔴🔴 **14.11.2026 — ШАГ 0 (`ATLAS_SOLVER_STRATEGY.md` §6):** доступ permissionless, WS без ключей; 10 дней Base — солверам **$562k из $4.36M после проскальзывания (12.9%)**, 73% премии у трёх солверов с балансом (залог не продают); флеш+продажа нам — потолок $211k, 97% cbBTC. EntryPoint Base `0x583dcfef…`, surcharge 10%, solver gas 6M, окно 2 с, 2 параллельных аукциона на BTC/ETH.
- **Экономика солвера мёртвая:** серчер отдаёт **~99% бонуса ликвидации как бид** в казну протокола, себе оставляет ~3%. Вся Atlas-группа за месяц (13 мая–15 июня 2026) заработала ≈$6.4k НА ВСЕХ при gross $222k. Заходить солвером — невыгодно (решение 2026-06-16).
- «Доминирование Atlas» на дашборде = **рекаптур протокола**, а не богатеющие конкуренты. Мы НЕ упускаем эти деньги — их забирает Aave/Chainlink by design.
- Edge остаётся в сегментах **без SVR**: DIRECT-фиды, Compound, Morpho (см. `project_arbitrum_strategy_decision`).

---

## Адреса (Arbitrum One)

### Инфраструктура Atlas/SVR

| Адрес | Роль |
|---|---|
| `0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1` | **Atlas EntryPoint** (общий; `metacall`, escrow, bond). Главная инфра-сигнатура детекта |
| `0x52b93fca1f672800b5fdbcbdaf7c76646470c506` | **Bid-sink = RBACTimelock** (казна SVR/протокола). Получает РОВНО `bidAmount`. ⚠️ net-ratio 1.0, но это НЕ бенефициар-солвер! (урок коррекции #2) |
| `0xce37d4178e39692746b83320a7f6a6d73d06f8c0` | Второй bid-sink (BID_SINKS в atlas_net_trace.py) |
| `0xd12810b19b596347a3afac206d3ca65d08594b3f` | Solver-контракт (прокси 340 B → impl `0xddef73a332…`); частый «competitor» в наших missed_liquidations |
| `0xac116abb94…` (усечён) | SVR-агрегатор — цель `transmit` внутри metacall |
| `0xe15bba987c…` (усечён) | Шаблон Execution Environment |
| `0xcb52acb25e…` (усечён) | Delegatecall-sandbox исполнения |
| `0x12cdc19f…` (усечён) | EOA-бот, подписант/gas-payer (~$0.05/tx) |

### Селекторы и топики

| Сигнатура | Значение |
|---|---|
| `0x4317ca01` | `metacall` на EntryPoint = вход Atlas-транзакции (в наших конфигах исторически назван `TRANSMIT_SECONDARY_SELECTOR`) |
| `0x439e2ef3` | `transmit` SVR-агрегатора (внутри metacall) |
| `0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b` | topic0 `SecondaryRoundIdUpdated` — досрочный SVR-unlock (наш `svr_apply_scheduler` подписан по WS, FIX-SECONDARY-WS 2026-06-26) |
| `0xac9650d8` | `multicall` в impl солвера (liquidationCall + свопы) |

### Самостоятельные OEV-боты (НЕ через общий EntryPoint)

| Адрес | Примечание |
|---|---|
| `0x8888888881f14c72d1aee10be0011a261fec8886` | Vanity-бот со своим контрактом (262 tx). Инфра-сигнатура его НЕ ловит → ручной seed `ATLAS_SEED_ACTORS` в dashboard. Держит ~97% бонуса (вне аукциона) |
| `0xFF1137243698…` (усечён) | «Atlas-style» бот из кейса interest_accrual ($1.7M debt-side промах) |

### Aave DualAggregator-фиды (операционно связаны с Atlas/SVR)

Aave на Arbitrum читает цены через EACAggregatorProxy → **DualAggregator** (OCR2, primary + secondary/SVR-стрим). Прямое `latestRoundData` видит свежий раунд раньше применения → единственное честное чтение применённой цены — `AaveOracle.getAssetPrice`.

| Актив | Proxy (наш CHAINLINK_FEEDS) | Aggregator за прокси |
|---|---|---|
| WETH (ETH/USD) | `0xbd41b1548a5a06544cbcf87c0c54864312842c00` | `0xa5e1a36938769cbd5a26f5e19d8fcb379f597c83` |
| WBTC (BTC/USD) | `0xde4af8b4747192ea29339d0feb36d9830d399134` | `0xE7c522c60bA7f1b5E398D2312593713e2B19aeb0` |
| LINK | `0x2c1c5eab455a91cead280b12650faaa7bfdd59e6` | `0x4c76F02E484e8ce9B6C2358CF9624BabC5531E9e` |
| ARB | `0x339a66699167d8bc7105c4b9772492d2576e5183` | `0xB72359B2dc04Ff363e094648DF78247c98297c20` |

---

## Механика (что происходит on-chain)

```
EOA-бот (0x12cdc19f…) → Atlas EntryPoint 0x8ad1ae9d….metacall (0x4317ca01)
  ├─ delegatecall Atlas-логика (валидация userOp/solverOps, escrow)
  ├─ CALL 0xac116abb94….transmit(0x439e2ef3)   ← досрочное обновление SVR-оракула
  └─ CALL Atlas.execute → Execution Environment (sandbox)
        └─ CALL solver 0xd12810b1… → impl 0xddef73a332… → multicall
              → liquidationCall(Aave) + свопы залога
  бид (нативный ETH, ровно bidAmount) → RBACTimelock 0x52b93fca…
```

**Аукцион = sealed-bid, НЕ latency-гонка** (подтверждено on-chain, 420 tx): relay отбирает оффчейн (в 411 из 420 tx ровно 1 solverOp), on-chain пробует по убыванию бида, выигрывает наибольший УСПЕШНЫЙ бид. Наша latency до секвенсера здесь edge не даёт — нужно лишь успеть в окно аукциона.

**SVR-канал:** оракул шлёт цену по двум каналам — публичный фид + приватный SVR-фид (на Arbitrum/Base/BNB через Atlas, на Ethereum через Flashbots MEV-Share). ~9% раундов разлочиваются досрочно (+1–3s) через `SecondaryRoundIdUpdated`.

---

## Экономика (замер 13 мая – 15 июня 2026, gross>$50: 955 событий / 682 tx / 31 актор)

| Сегмент | tx | Gross | Бид протоколу | Остаётся актору |
|---|---|---|---|---|
| Atlas-аукцион (через EP) | 230 | $222k | $220.7k (**99%**) | **$6.4k (~3%)** |
| Vanity `0x8888…` (свой контракт) | 95 | $8.6k | $0 | ~97% |

**Перезамер J6 (30.09.2026, 570 tx 01.06–30.09, `liquidation_engine_v3/scripts/atlas_solver_economics.py`,
ревью v3 раунд 4 §4.7.1):** 90 сут — премия $46.1k, бид **96.1%**, маржа до свопа 3.9%, **после свопа 2.5% ($1.1k на 19
солверов)**; июньский крах — бид 90.5%, до свопа 9.5%, **после свопа 2.1%** (слиппедж p50 4.3% премии). Аукцион закрытый
(1 solverOp в цепи в 561/570 tx). «Мы солвером» ≤ $1.1k/90 сут, ≤ $4.4k за крах при идеальном участии → **не входить**
(подтверждено). Триггер пересмотра: бид < 85% на факте после свопа за месяц или смена правил аукциона. Бид платится
разворотом WETH (`Transfer → 0x0` на aeWETH), прибыль часто уходит на EOA солвера в той же tx.

Решающий метод: декод `bidAmount` из события `SolverTxResult` (`atlas_bid_scan.py`). **Урок:** адрес с net-ratio 1.0 в трейсе — это казна, куда платят ставку, а не бенефициар; всегда сверять с явным `bidAmount`.

---

## Детект Atlas в наших системах

**Dashboard** (`dashboard/collector/config.py`, помечает `is_atlas`, исключает из конкурентных метрик):
1. `tx.to == 0x8ad1ae9d…` (EntryPoint), ИЛИ
2. селектор входа == `0x4317ca01`, ИЛИ
3. адрес в `ATLAS_SEED_ACTORS` (vanity-боты со своим контрактом — пополняется по форензике).

**Движок** (`workers/svr_apply_scheduler.py`): WS-подписка на `SecondaryRoundIdUpdated` (мгновенный getAssetPrice + fire при досрочном unlock) + предсказание apply_ts по `cutoffTime`; `analytics/competitor_audit_v3.py` знает EntryPoint и декодит metacall.

**Miss-метрики движка** (FIX-ATLAS-MISS, 2026-07-26, коммит `e6247538`): `analysis/liquidation_call_monitor.is_atlas_capture()` — ликвидатор ∈ `config.ATLAS_LIQUIDATORS` ИЛИ `tx.to == EntryPoint` / селектор `metacall` (tx и так тянется ради gasPrice, доп. RPC нет). Флаг ложится в `missed_liquidations.is_atlas` и исключает запись из: TG `/missed_liquidations` (своя корзина 🏛 вместо «⚔️ РАССЛЕДОВАТЬ»), `get_competitor_stats_from_missed`, сумм `total_missed_gross/net` в `full_report_v3`. История бэкфиллена по адресам 2026-07-26 (528 строк всего, 24 за 30 дней = $1495 «убытка», которого не было).

🔴 **Детект по адресу ликвидатора НЕДОСТАТОЧЕН.** Замер 2026-07-26 на 30 днях: из $2 187
«промахов», прошедших адресный фильтр, **$1 414 (13 событий) оказались Atlas** по tx-подписи —
solver-адрес в событии `LiquidationCall` у них меняется. Авторитетный признак один: `to` ==
EntryPoint либо селектор `metacall` у самой транзакции. Адресный список — только быстрый
пре-фильтр. Реальные конкуренты за те же 30 дней: $778.

**Быстрый рецепт «участвовал ли Atlas в ликвидации X»:**
1. Найти LiquidationCall (topic0 `0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286`, user = topic3) на Aave Pool `0x794a61358d6845594f94dc1db02a252b5b4814ad`.
2. По tx: `to` == EntryPoint? селектор == `0x4317ca01`? liquidator == solver `0xd12810b1…` или seed-актор?
3. В том же блоке/tx — `SecondaryRoundIdUpdated` на агрегаторе? (= досрочный SVR-unlock, классический Atlas-бэкран).

⚠️ **Анти-пример (фантом 2026-07-18):** сам факт «мы ревертнули, а цена странная» ≠ Atlas. Тогда никакого transmitSecondary/metacall в окне не было, никто не ликвидировал вообще — отрава пришла от замороженной реплики Alchemy (см. `project_phantom_crash_stale_rpc_2026-07-18`). Обычный transmit Chainlink-форвардера имеет селектор `0x6fadcf72` (`forward`) — это НЕ Atlas.

---

## Наша стратегическая позиция

- **Солвером в Atlas НЕ заходим** (2026-06-16): маржа ~3%, аукцион гипер-конкурентный, протокол рекаптурит почти весь OEV. Онбординг при этом permissionless (бонд ~0.1 ETH `depositAndBond`, контракт с `atlasSolverCall`, WS `wss://svr-bid-endpoint.chain.link/ws/solver`, EIP-712-биды) — если экономика когда-то изменится, порог входа низкий.
- Atlas-сегмент в наших miss-метриках **исключаем** — это не упущенная прибыль.
- Известный ущерб от Atlas нам: $53 за 17ч слепоты breakdown-воркеров 2026-07-04 (полуночная смерть тредов) — и то потому, что мы сами лежали.
- Edge ищем там, где SVR нет: Aave DIRECT-фиды, Compound (LIVE), Morpho (Фаза C), Base Morpho (`SVR_EXPANSION_PLAN.md`).

---

## Atlas НА BASE — подтверждено ончейн 2026-09-01

Разбор пролива 30/31.08 на le-base (`liquidation_engine_base/docs/fixes/2026-08-31_*.md` §12)
показал: топ-2 «конкурента» на Morpho/Base ходят через **тот же Atlas**.

| | Base | Arbitrum |
|---|---|---|
| Atlas EntryPoint | **`0x583dcfef0d240dc80753f0f0b26513fee27d9b77`** (`name()="Atlas ETH"`, `symbol()="atlETH"`) | `0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1` |
| селектор входа | `0x4317ca01` (`metacall`) — тот же | `0x4317ca01` |
| солвер | `0xd12810b1…594b3f` — **тот же адрес, что уже в таблице выше** | он же |
| второй солвер | `0xdd1c219f…ebc62a` (16 ликвидаций) | — |

За ночь 30/31.08 через этот EntryPoint прошло **43 из 70** ликвидаций Morpho и ~94% премии
($4 814 из $5 120). Пример: блок 50672153, `from 0x92e83da3bda8bf72aa855fb587f626d1b2770190`,
gas 9 776 027.

🔴 **Механика ТА ЖЕ, что на Arbitrum.** Первая версия этого раздела утверждала обратное —
«на Base SVR нет, это бэкран, гонка честная». Вывод был сделан по одному признаку (обычный
`AnswerUpdated` на idx 1633 против metacall на idx 2582), без проверки самого фида, и
опровергнут замерами в тот же день:

- `typeAndVersion()` по всем `CHAINLINK_FEEDS` Base: **все 8 резолвящихся USD-фидов —
  `DualAggregator 1.0.0`** (cbXRP `0xfa9ebd1f`, cbADA `0x540e67a1`, cbDOGE `0x243d5582`,
  cbBTC/tBTC `0xe5ec87a3`, WETH `0x05c84a58`, SOL `0x57b82354`, AAVE `0x4b6f092e`).
  Остальные 8 ревертят — capped/composite-адаптеры, они и так не стримят `AnswerUpdated`.
- `SecondaryRoundIdUpdated` внутри tx: **14 из 14** Atlas-транзакций, **0 из 18** чужих.
- Решающий тест на оракуле рынка cbXRP/USDC (`0x031b2efC…` → `BASE_FEED_1 = 0x9f0c1dd7…`):
  transmit **без** разлока → цена оракула не меняется и применяется только через **6 блоков
  ≈ 12 с** (cutoff); transmit в N + `SecondaryRoundIdUpdated` в N+1 → цена меняется **ровно
  в N+1**. До разлока новой цены не существует ни на `latest`, ни на `pending`.

**Экономика Atlas на Base** (43 ликвидации / 14 tx; бид из `SolverTxResult` `0x94e79da376`,
`bidToken = address(0)`, `dAppControl = 0xa5e1a36938769cbd5a26f5e19d8fcb379f597c83` — один и
тот же во всех 14; премия из `Liquidate` по оракулу рынка в том же блоке; ETH $2 409.76):

| | | доля |
|---|---:|---:|
| премия | **$4 814.53** | 100% |
| − бид | **−$4 393.39** (1.8232 ETH) | **91.3%** |
| − газ | −$5.35 | 0.1% |
| = солверу до слиппеджа | **$415.79** | **8.6%** |

Средняя ликвидация: премия $111.97 → солверу $9.67 ДО слиппеджа на тонких cbXRP/cbDOGE/cbADA.
Вывод тот же, что для Arbitrum (`project_atlas_net_economics`): **внутри Atlas-аукциона
конкурировать невыгодно.**

🎯 **Доступен сегмент ПОСЛЕ разлока/cutoff** — 27 ликвидаций на **$305.18** (6% премии ночи),
его берут девять не-Atlas ботов, заходя в тот же блок сразу за разлоком (`0x851B684D`:
idx 2609 сразу за Atlas idx 2582, 7 ликвидаций). Под это у нас уже написан
`svr_apply_scheduler` (WS на `SecondaryRoundIdUpdated`), но он подписан на **1 агрегатор**:
`DUAL_AGGREGATOR_ASSETS = {WETH, WBTC, LINK, ARB, AAVE}` унаследован с Arbitrum
(`config.py:2518`). Расширить набор под Base — самая дешёвая правка с реальной отдачей.
Детект Atlas — по инфра-сигнатуре (EntryPoint + `metacall`), НЕ по списку адресов
([[feedback-oev-relay-forensics-method]]).
