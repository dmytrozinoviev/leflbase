# Разбор пролива 2026-08-28 (свеча 16:00 UTC) — упущенные $2 362 на cbADA/USDC + деградация RPC-контура

**Дата разбора:** 2026-08-28 (18:00–19:10 UTC)
**Объект:** `liquidation_engine_base/` + прод-инстанс Virginia (`34.228.31.133`, `/opt/le-base/`, Postgres)
**Повод:** три Telegram-алерта `🩺 ws_lead stuck: tBTC` (16:34, 17:04, 17:49 UTC / 19:34, 20:04, 20:49 EEST)
и вопрос пользователя: «было падение, есть ли ошибки в движке; были ли реальные ликвидации в свече 19:00».

**Метод:**
- полный journald сервиса `le-base` за сутки (буферизация починена 14.08, таймстампы валидны);
- прод-БД Postgres (`liq_gate_skips`, `missed_liquidations`, `protocol_borrowers`, `price_updates`, `watchlist_live`);
- **независимый ончейн-скан** через бесплатные публичные RPC (`base.drpc.org`, blockpi, 1rpc) —
  все `Morpho.Liquidate` за 12:00–18:20 UTC, историческое состояние позиции по блокам,
  `idToMarketParams` / `oracle.price()` / `BASE_FEED_1` / `description()`;
- blue-api (`blue-api.morpho.org/graphql`) — состав рынков и HF-срез для перекрёстной проверки нашей БД;
- чтение кода: `services/morpho_positions_fetcher.py`, `services/morpho_discovery.py`,
  `services/morpho_census_api.py`, `services/flashblocks_feed.py`, `workers/morpho_scan_worker.py`,
  `workers/morpho_hf_worker.py`, `workers/morpho_gate.py`, `workers/oracle_tx_worker.py`,
  `workers/price_worker.py`, `core/adapters/morpho_adapter.py`, `core/gates/safety_floor.py`, `config.py`.

> Alchemy для разовых проверок не использовался (правило `feedback_no_alchemy_for_adhoc_checks`).

---

## TL;DR

**Сервис не падал.** `active (running) since Sun 2026-08-23 09:18:11 UTC`, `NRestarts=0`, Memory 208 МБ,
ни одного `traceback` / `Exception in thread` / kill-switch за двое суток. Упал **рынок**.

**Реальные ликвидации в свече были — 4 штуки, все в рынке cbADA/USDC.** Одна из них была наша по всем
фильтрам: **$18 630 repaid, премия $2 361.57**, забрал `0x39B1bC83` в блоке 50572467.

**Почему мимо — три независимые причины, каждая сама по себе достаточна:**

| # | Причина | Статус |
|---|---|---|
| **A1** | Рынок cbADA живёт на Chainlink **ADA/USD**, которого нет в `CHAINLINK_FEEDS`. Мы не видим transmit, задающий момент срабатывания, и приходим минимум на блок позже конкурента. Тот же зазор у всего периметра P2 (cbDOGE/cbXRP/SOL/KTA) | **новый, не чинился** |
| **A2** | Операторы по 0.0004 ETH → **потолок подписуемой прибыли $6**. $2 362 не подписывается по построению | P0-3 от 21.08, **открыт 8-й день** |
| **A3** | `RPC_WARM = base.lava.build` отдаёт **410 Gone** (сервис закрыт). Половина ценовых поллов бьётся в мёртвую ноду → возраст выборки вылезает за 900 с → safety floor рубит фаер (`price_unseeded`) | **новый** |

Плюс четыре дефекта поменьше (B1–B4 ниже) и подтверждение, что **телеметрия честная**: наш
`missed_liquidations` совпал с независимым ончейн-сканом 1:1 (8 из 8 событий за день).

---

## 1. Что было на самом деле: ончейн-факты

### 1.1 Все ликвидации Morpho на Base за 12:00–18:20 UTC (независимый скан)

Скан: `eth_getLogs(address=0xBBBBBbbB…, topic0=Liquidate)` по блокам 50565000–50576500, чанками по 9000.

```
50565397 12:29:01 mkt=f2a59ad1aec6 caller=0x2ea89fc4 borrower=0x57c908f5 repaid_raw=500003        seized_raw=2577160
50565511 12:32:49 mkt=9125d0fa03c3 caller=0x2ea89fc4 borrower=0x57c908f5 repaid_raw=500005        seized_raw=1154944
50568143 14:00:33 mkt=8793cf302b8f caller=0x39b1bc83 borrower=0x9d5d9683 repaid_raw=150715986     seized_raw=62600772656977438
50568216 14:02:59 mkt=73527ddd796e caller=0x39b1bc83 borrower=0x57c908f5 repaid_raw=500010        seized_raw=652034176
50571836 16:03:39 mkt=d7520ad198b4 caller=0xd12810b1 borrower=0x4a4e968e repaid_raw=19910809      seized_raw=110912917
50572467 16:24:41 mkt=d7520ad198b4 caller=0x39b1bc83 borrower=0xdf9af3cd repaid_raw=18630143586   seized_raw=104423125827
50572467 16:24:41 mkt=d7520ad198b4 caller=0x39b1bc83 borrower=0xef7c63c4 repaid_raw=106939440     seized_raw=599402274
50572496 16:25:39 mkt=d7520ad198b4 caller=0xd12810b1 borrower=0x8b958eac repaid_raw=55205075      seized_raw=311155173
total liquidations 8
```

**Совпадение с нашей БД: 8/8.** `missed_liquidations` содержит ровно эти события с теми же блоками,
конкурентами и суммами. Слепых зон в детекте нет — P1-1 (телеметрия промахов) работает как задумано.

### 1.2 Окно пролива (16:00–16:26 UTC) — всё в одном рынке cbADA/USDC

| UTC | заёмщик | repaid | премия | забрал | наш вердикт |
|---|---|---|---|---|---|
| 16:03:39 | `0x4a4E968e` | $19.91 | $2.52 | `0xD12810B1` | filtered: below_min_debt |
| **16:24:41** | **`0xDF9aF3Cd`** | **$18 630.14** | **$2 361.57** | `0x39B1bC83` | **ADDRESSABLE** |
| 16:24:41 | `0xEf7c63C4` | $106.94 | $13.56 | `0x39B1bC83` | filtered: below_min_debt |
| 16:25:39 | `0x8b958EAc` | $55.21 | $7.00 | `0xD12810B1` | filtered: below_min_debt |

Три из четырёх ниже `MORPHO_MIN_DEBT_USD=200`. Реальный шанс был **один**.

Два конкурента, оба уже знакомы по разбору 21.08: `0x39B1bC83…`, `0xD12810B1…`.

---

## 2. Разбор упущенного шанса ($2 361.57), по блокам

**Позиция:** `0xDF9aF3Cd11f9cCd73988e51415f25DFb3D0cd85B`, рынок
`0xd7520ad198b497b6eb75bc690268f4597630dbc12e305e9d4105843bab36e41d` (cbADA/USDC).

`idToMarketParams`:
```
loanToken       0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913  (USDC, 6)
collateralToken 0xcbADA732173e39521CDBE8bf59a6Dc85A9fc7b8c  (cbADA, 6)
oracle          0x35D87a743D1F2f7CaFb42D855dC1c5Df857Ce45f
lltv            0.625  → LIF = 1/(1−0.3·(1−0.625)) = 1.1268 (совпало с премией 12.68%)
```

### 2.1 Ончейн-HF по блокам (архивное чтение через dRPC)

Коллатераль 147 920.24 cbADA, долг $18 630.14 — **неизменны последние 6.7 суток**
(последняя модификация позиции: блок 50282273 `Borrow` + 50282354 `SupplyCollateral`).

```
blk=50572466  16:24:39  oracle_px=0.202398  coll=147,920  debt=18,630  HF=1.0044
blk=50572465  16:24:37  oracle_px=0.202398                              HF=1.0044
blk=50572457  16:24:21  oracle_px=0.202398                              HF=1.0044
blk=50572437  16:23:41  oracle_px=0.202398                              HF=1.0044
blk=50572317  16:19:41  oracle_px=0.202398                              HF=1.0044
blk=50572167  16:14:41  oracle_px=0.203506                              HF=1.0099
blk=50570000  15:02     oracle_px=0.211037                              HF=1.0473
--- блок ликвидации ---
blk=50572467  16:24:41  oracle_px=0.201025  →  HF ≈ 0.9976  →  ликвидируемо
```

**Позиция стала ликвидируемой ровно в блоке ликвидации.** Обновление оракула на −0.68%
(0.202398 → 0.201025) и заход конкурента — **один и тот же блок**.

### 2.2 Чем на самом деле оценивается этот рынок

```
oracle 0x35D87a743D1F2f7CaFb42D855dC1c5Df857Ce45f
  BASE_FEED_1  = 0x34cD971a092d5411bD69C10a5F0A7EEF72C69041  → description() = "ADA / USD"
                 aggregator = 0x540e67A10128A32bD7dEE10067FD6e9c528201d3
  BASE_FEED_2  = QUOTE_FEED_1 = QUOTE_FEED_2 = 0x0
```

Аналогично cbDOGE-рынок `0x73527ddd…`: oracle `0xA9D36600Fb9eba7548857e61F836Ec951e3091B2` →
`BASE_FEED_1 = 0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57` = **"DOGE / USD"**.

### 2.3 Что видел движок

- **Слежение работало.** Проверка нашей БД против blue-api по десяти cbADA-заёмщикам:
  `0x301A4ED3` 1.01845 vs 1.0185 · `0x9CF6A34a` 1.02177 vs 1.0218 · `0xa4A351C4` 1.03014 vs 1.0301 ·
  `0x568C3898` 1.04310 vs 1.0431 · `0x16fFd09A` 1.05293 vs 1.0531 · `0xb9B7813A` 1.10628 vs 1.1063 ·
  `0x3c6DdBc3` 1.17414 vs 1.1741 — совпадение до 4-го знака, `hf_updated_at` свежий (18:28 UTC).
  Рынок cbADA **скоупится и рефрешится корректно**.
- **`hf_last=1.1092` в логе промаха — это ПОСТликвидационное состояние**, а не то, что мы видели до.
  Запись дочитана через ~18 с после блока: `protocol_borrowers` в 16:56 держит
  `debt_usd=4995.88, coll_usd=8852.25` = ровно остаток позиции после изъятия 104 423 cbADA.
  Ложный след «мы вели не тот рынок» (у заёмщика есть второй рынок cbDOGE/USDC с HF≈1.11) —
  **проверен и опровергнут**.
- В preconf-фиде мы **увидели чужую транзакцию**:
  `16:24:40 [FLASHBLOCKS] competitor_preconf morpho borrower=0xdf9af3cd… tx=0x94616f6fcc blk=50572467`
  — то есть за ~1 с до включения, но это сигнал «нас обошли», а не шанс.

### 2.4 Вывод по шансу

Позиция висела на HF 1.004–1.01 минимум 10 минут и была **корректно** не тронута (гейт прав:
HF > 1 → фаер = гарантированный revert). Момент, когда она стала добычей, задал **transmit Chainlink
ADA/USD**. Кто видит transmit заранее — берёт позицию в том же блоке; кто узнаёт из опубликованного
блока — приходит вторым.

**У нас ADA/USD не отслеживается ни одним из трёх путей:**
- `CHAINLINK_FEEDS` (config.py:1110) — 12 символов, ADA/DOGE/XRP/SOL/KTA там нет;
- `oracle_tx_worker` строит `feed_map` из `CHAINLINK_FEEDS` → фида нет → нет `set_onchain_round_seen`;
- `services/flashblocks_feed.py` смотрит адреса из `resolve_aggregators()`, который тоже читает
  `config.CHAINLINK_FEEDS` (`services/chainlink_aggregators.py:118`) → preconf-форы (~2 с, как у
  WETH/cbBTC/AAVE) по этим активам не существует.

Цена cbADA у нас берётся из `DEX_SPOT_PRICE_FEEDS` (config.py:1509, пул cbADA/cbBTC на Aerodrome,
поллинг 30 с). Этого достаточно, чтобы **вести** позицию, и принципиально недостаточно, чтобы
**выиграть** момент срабатывания: DEX-спот двигается непрерывно, а HF рынка ступеньками по transmit'ам.

---

## 3. Дефекты, найденные попутно

### A2 (P0-3, открыт с 21.08) — операторы не могут подписать ставку

```
Aug 28 18:24:31 [OPERATORS] ETH balances: 0x567E0065=0.0012(≤$18) 0x1C137093=0.0004(≤$6)
  0x3F41272b=0.0004(≤$6) 0xEdbd00e5=0.0004(≤$6) 0x1cD78507=0.0004(≤$6)
  | signable-profit target $200 @ gas_limit 1400000
```

Под EIP-1559 нода резервирует `gasLimit × maxFeePerGas` целиком → **потолок подписуемой прибыли $6
на кошелёк**. Шанс на $2 362 не уехал бы даже при выигранной гонке. Восьмой день в этом состоянии.

### A3 — `RPC_WARM` мёртв (410 Gone), price_worker ротирует обратно в него

```
$ curl -s -o /dev/null -w '%{http_code}' -X POST https://base.lava.build -d '{"method":"eth_blockNumber",...}'
410
```

`workers/price_worker.py:931`: `_http_urls = [u for u in [RPC_WARM, RPC_COLD] if u]` — **список ровно
из двух** URL, один из которых постоянно мёртв. Строки `:1067-1071`: после 3 фейлов идёт
`_http_idx = (_http_idx + 1) % len(_http_urls)` — то есть через один шаг **возврат на мёртвую ноду**.
В логах это видно буквально:

```
16:33:15 [PRICE] tBTC poll error: 410 Client Error: Gone for url: https://base.lava.build/
16:33:15 [PRICE] HTTP 3× fail — switching to https://base.lava.build     ← обратно в мёртвую
```

**3 024 строки `[PRICE] … poll error` за 3 часа.**

Последствия, наблюдаемые в проде:
1. `liq_gate_skips` id=1181, `2026-08-28 16:28:19`, `MORPHO_FLOOR / price_unseeded:weETH`,
   `hf=0.99934`, `market_id=fd0895ba…`, борроуер `0x9558B339`. Возраст выборки цены перевалил за
   `MORPHO_PRICE_MAX_AGE_SEC=900` (`core/adapters/morpho_adapter.py:87`), floor зарубил фаер
   (`core/gates/safety_floor.py:103`). В этом конкретном случае `onchain_hf=1.0054` — денег не
   потеряли, но механизм рабочий блокиратор на любом реальном шансе.
2. Bootstrap при старте 23.08: `prices bootstrapped: 5/12 Chainlink feeds + 1/6 DEX-spot loaded`.
3. `[PRICE] ONCHAIN_RATIO_FAIL weETH/wstETH/rETH … 429 … mainnet.base.org` — второй URL списка сам под 429.

### A3-bis — алерты `ws_lead stuck: tBTC` = тот же мёртвый lava + неверный текст

`workers/oracle_tx_worker.py:209-276` (`_ws_lead_watchdog`, FIX-1.5): при `ws_lead>1000 мс` дольше 120 с
делает `latestRoundData()` через w3 из `rpc_logs_pool` — а там тот же lava:

```
17:59:14 [ORACLE_TX] WS_LEAD_WATCHDOG re-confirm failed tBTC: 410 Client Error: Gone for url: https://base.lava.build/
17:59:14 [ORACLE_TX] WS_LEAD_WATCHDOG tBTC stuck lead=961252ms for 721s → re-confirm FAILED
```

Каждые 30 с, TG-алерт раз в 30 мин на актив — это и есть три твоих сообщения.

**Текст алерта к этому деплою неприменим:** «gate 16 блокировал fires» относится к Aave-пути
(`workers/sniper_gates.py`), а здесь `SUPPORTED_PROTOCOLS = ["morpho"]` (config.py:203) —
`main.py:622,686` пропускает 24 Aave-воркера, gate 16 не исполняется вообще. `oracle_tx_worker`
запускается безусловно (`main.py:628`, он общий для ценового контура), поэтому watchdog жив,
а причина в алерте — унаследованная от v3 неправда. **Сигнал под алертом есть (мёртвый RPC),
но объяснение вводит в заблуждение.**

### A4 — бесплатный RPC-пул исчерпан

`[RPC_PROTOCOL_POOL]` за 3 часа (15:00–18:00 UTC), разбивка по провайдерам:

```
173 publicnode (429)   168 Tenderly (429)   153 blastapi (429)   145 dRPC (429)
 73 base.org  (429)     62 BlockPI  (429)    58 GetBlock (402!)   51 GetBlock (429)
 36 Chainstack(429)     24 BlockPI  (402!)    8 Lava    (429)      3 Chainstack (402)
≈ 950 ошибок за 3 часа
```

**402 Payment Required у GetBlock и BlockPI** — квоты выбраны. Итог в heartbeat:

```
[MORPHO_REFRESH] watchlist=1686 hot=33 maint=646 obs=1007 liquidatable=0 | records=1686 census=65151
  | refreshed=395 admitted=300 priority=2 | loop=19.7s (max 46.4s) | rpc=169 in 50s, throttle_wait=30.7s
  | adm_queue=53350 (never=0, lag=2946s, cycle≈58.0m) | cumulative(128.7h): evicted=4652 evict_held=0 errors=16
```

`throttle_wait ≈ 30 с из каждых 50 с` — движок больше половины времени ждёт слот. Admission-цикл
44–58 мин при очереди 53 350.

### B1 — preconf-фид отдаёт устаревшие логи, монотонности round нет

Одна и та же чужая ликвидация переиграна четырежды:
```
16:24:40  competitor_preconf morpho borrower=0xdf9af3cd… tx=0x94616f6fcc blk=50572467
16:26:40  competitor_preconf … тот же tx, тот же блок
16:53:29  competitor_preconf … тот же tx
18:29:29  competitor_preconf … тот же tx        ← через 2 часа
```
И оракульные события приходят не по порядку:
```
16:33:24  oracle_preconf cbBTC price=77843.68 round=87528 blk=50572729
16:34:12  oracle_preconf cbBTC price=77701.39 round=87527 blk=50572669   ← старше предыдущего
16:34:24  oracle_preconf cbBTC price=77707.44 round=87529 blk=50572759
```

`services/flashblocks_feed.py:277-287` — дедуп только по ключу `(feed, roundId)` / `(borrower, tx)`
с `_SEEN_TTL = 90.0`. После TTL тот же лог проходит заново, и `_handle_answer_updated` зовёт
`set_oracle_pending_price(asset, price)` (`cache/price_cache.py:587`), где **нет проверки на
монотонность раунда** — pending-цена перезаписывается более старой. Класс — BUG-DUP-WBTC
(`feedback_price_cache_round_id_guard`) / фантомный краш от stale RPC.

### B2 — census-сид скоупинг-карты 28.08 вернул 0

```
Aug 23 09:40:00 [MORPHO_CENSUS] startup seed: 53642 active borrowers across 312 markets → scoping map
Aug 24 00:07:09 [MORPHO_CENSUS] seeded candidate universe: 53796 …
Aug 25 00:29:23 … 54102     Aug 26 00:51:52 … 54455     Aug 27 01:13:29 … 54707
Aug 28 01:36:04 [MORPHO_CENSUS] seeded candidate universe: 0 active borrowers across 314 markets → scoping map
```
При этом в той же строке `done: 65081 fetched | +65081 new` — то есть blue-api отдал данные,
а `ingest_census_markets` вернул 0. Карта в памяти кумулятивна (`_map_borrowers` делает
`setdefault().update()`), поэтому сегодня это не выстрелило — но **после рестарта в такой день
вотчлист собирался бы из воздуха**.

Рядом — системная слабость того же места: `services/morpho_discovery.py:_filter_and_upsert` зовёт
`fetcher.active_borrowers(...)` (без `_ex`), а `active_borrowers_ex` возвращает вторым значением
`unread` — множество пар, чьё состояние прочитать не удалось. В варианте без `_ex` непрочитанные
**молча выпадают** из `active` и, значит, из скоупинг-карты. Это тот же fail-open, который
для эвикшена уже чинили в P0-1 (21.08), но для **приёма в карту** он остался.

### B3 — эвикшен по одному рынку сносит заёмщика из всех

`services/morpho_discovery.py:_evict_closed` при `borrowShares == 0` в одном рынке зовёт
`_unmap_borrower(borrower)` — а тот идёт по **всем** рынкам (`for bs in _market_borrowers.values(): bs.discard(...)`)
— плюс `db.mark_protocol_borrower_inactive` и `_feeder.evict_borrower`. Заёмщик с живым долгом в
другом рынке выпадает целиком до следующего census (24 ч).

### B4 — одна запись на заёмщика при мультирыночных позициях

`cache/morpho_record_cache.py` ключуется **только по адресу**, а `fetch_multi_user_positions_ex`
(`services/morpho_positions_fetcher.py:695-716`) оставляет одну «худшую» позицию
(ликвидируемая → меньший HF → больший долг). Следствия:
- у заёмщика с N рынками N−1 позиций между сканами не имеют ни записи, ни `liq_price`, ни якоря;
- `morpho_asset_index.set_borrower(borrower, assets, coll)` тоже один на заёмщика — тик по
  коллатералю «скрытой» позиции не будит нужный бакет.

Сегодня это **не** было причиной промаха (проверено), экспозиция ограничена
`MORPHO_EMERGENCY_AGE_SEC=300` (перевыбор худшей позиции минимум раз в 5 мин), но дефект реальный.

---

## 4. Состояние инстанса на момент разбора

```
Active: active (running) since Sun 2026-08-23 09:18:11 UTC; 5 days
Main PID 144082, Tasks 50, Memory 208.2M, CPU 17h47m
NRestarts=0 · traceback/kill-switch за 27–28.08: 0
Mem: 914 total / 356 used / 59 free / 330 available   ← t3.micro, 1 ГБ, по-прежнему тесно
watchlist 1641–1686 · census 65 140 · adm_queue 53 350 (lag 2946 s, cycle ≈58 мин)
cumulative(128.7h): evicted=4652, evict_held=0, errors=16
```

`liq_gate_skips` за 6 часов — **одна** строка (A3 выше). `executions` / `execution_attempts` — пусто.

---

## 5. План фиксов — ВЫПОЛНЕНО 2026-08-28 (вечер)

> Статус на конец сессии: **весь код-периметр закрыт**, открыт только P0 (деньги на
> операторах — инфраструктура, не код) и часть P3 (продление платных квот).
> Тесты: 618 passed / 3 failed / 8 errors — все три падения и все восемь ошибок
> **преддекватны** (Aave-путь `test_sniper_gates::TestHappyPath` и фикстура БД
> `test_resurrect_scan`), базовая линия до правок была 5 failed / 8 errors: два
> протухших census-теста починены попутно. Новый файл — `tests/test_proliv_2026_08_28_fixes.py`
> (31 тест на всё нижеперечисленное).

### 🔴 Решение по порогам (пользователь, 2026-08-28)
Движок за 16 суток боевого режима не сделал **ни одного** исполнения. Пока это так, любой
порог «на прибыльность» проверяет не экономику, а нашу веру в пайплайн. Задача сменилась:
**взять ЛЮБУЮ ликвидацию и увидеть весь путь до receipt'а.**

| | было | стало | почему |
|---|---|---|---|
| `MORPHO_MIN_DEBT_USD` | 200.0 | **10.0** (env) | три из четырёх ликвидаций свечи 28.08 отсеклись именно им: $19.91, $55.21, $106.94 |
| `MORPHO_MIN_PROFIT_USD` | 3.0 | **0.50** (env) | `estimate_net_profit_usd` уже вычитает своп-фи, слиппедж, премию флеша И ГАЗ — $0.50 это «покрыли газ и заработали полдоллара» |

Оба выведены в env — вернуть боевые значения после первых receipt'ов можно без правки кода.
**Гейт срабатывания НЕ тронут** (`MORPHO_HF_EXECUTION_THRESHOLD=0.9997`, ончейн-confirm
включён): 28.08 он отработал верно, ослаблять там нечего (см. §6). Отдельный приятный
эффект: мелкий шанс требует мелкой ставки, а её кошельки с 0.0004 ETH **могут** подписать —
то есть до пополнения операторов доступны ровно те шансы, которые старый порог выбрасывал.

### P0. Газ на операторах — 🔴 ОТКРЫТ (инфраструктура)
- [ ] Пополнить `0x1C137093`, `0x3F41272b`, `0xEdbd00e5`, `0x1cD78507` до 0.02–0.05 ETH.
- [ ] После пополнения — решение по `MORPHO_RBF_ENABLED` (`workers/morpho_rbf.py` готов).
- [ ] Проверить `[OPERATORS] … signable-profit` в логе: потолок должен стать ≥ target $200.

### P1. Периметр подписан на свои Chainlink-фиды — ✅ СДЕЛАНО
Резолв ончейн: `scripts/fixes_2026-08-28/resolve_perimeter_feeds.py` (blue-api → все 314
рынков Base → `BASE_FEED_1` оракула рынка → `description()`; только бесплатные публичные RPC).

- [x] Добавлены в `config.CHAINLINK_FEEDS` — этого достаточно, чтобы фид подхватили и
      `oracle_tx_worker` (`feed_map`), и preconf-вотч (`resolve_aggregators` читает тот же словарь):

      cbADA  → 0x34cD971a092d5411bD69C10a5F0A7EEF72C69041   ADA / USD   (рынок 0xd7520ad1…, $1.84M)
      cbDOGE → 0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57   DOGE / USD  (рынок 0x73527ddd…, $2.21M)
      cbXRP  → 0x9f0C1dD78C4CBdF5b9cf923a549A201EdC676D34   XRP / USD   (рынок 0xd4a903dc…, $42.8M)
      SOL    → 0x975043adBb80fc32276CbF9Bbcfd4A601a12462D   SOL / USD   (рынок 0x7dc02ff6…, $4.50M)

- [x] 🆕 **Найдено сверх плана: WETH и cbBTC были подписаны на фиды Aave, а не Morpho.**
      Это ДВА РАЗНЫХ инстанса фида со своими раундами и своими моментами transmit'а:

          ETH/USD  Aave 0x9dA00D23 (aggregator 0xD772F6D9)  vs  Morpho 0x71041ddd (0x05c84a58)
          BTC/USD  Aave 0x3A932b28 (aggregator 0x13723399)  vs  Morpho 0x64c91199 (0xe5ec87a3)

      Замер 28.08: $2431.31 (age 98s) против $2429.69 (age 140s) — расхождение 0.07% и
      разные updatedAt. То есть по двум САМЫМ КРУПНЫМ рынкам периметра (cbBTC/USDC $1.34B,
      WETH/USDC $78M) мы смотрели на соседний светофор. Переподписаны на фиды Morpho
      (WETH, cbBTC, tBTC). ⚠️ При возврате Aave в `SUPPORTED_PROTOCOLS` вернуть Aave-адреса
      (они в комментарии рядом) или развести фиды по протоколам.

- [x] Приоритет источников: **Chainlink основной, DEX-спот фолбэк.** `_dex_spot_price_worker`
      для символа с Chainlink-фидом пишет только когда выборка Chainlink протухла
      (`_chainlink_sample_stale`) — иначе поллер раз в 30с затирал бы оракульную цену своей
      (`update_oracle_price(round_id=None)` перезаписывает всегда) и preconf-фора обнулялась бы.
- [x] Бюджет свежести следует за основным источником: `morpho_adapter.price_is_fresh` даёт
      Chainlink-символам широкое окно (`MORPHO_PRICE_MAX_AGE_SEC=900`), а не тугое DEX-овое
      (180с) — иначе штатная 300-секундная каденция HTTP-поллинга читалась бы как мёртвый фид.
- [x] `CHAINLINK_LATEST_ANSWER_ONLY` — новые фиды туда НЕ добавлены: обычные прокси,
      `latestRoundData()` проверен ончейн, работает.
- [x] Нагрузка: +4 символа в HTTP-поллинг (16 фидов, каденция 300с при живом WS) —
      на фоне 3 024 полла в мёртвую ноду за 3 часа это шум.
- [ ] **НЕ добавлены, проверено:** `KTA` (рынок 0x6b526941…, $2.7k) и `USDe`
      (рынок 0x54cf9be5…, $298M) — у их оракулов `BASE_FEED_1` ревертит `'no data'`, то есть
      оракул не `MorphoChainlinkOracleV2`-совместимый. Для них DEX-спот остаётся
      единственным источником, preconf-форы у них не будет до отдельного разбора формата.

### P2. Ценовой контур (мёртвый RPC) — ✅ СДЕЛАНО
- [x] `base.lava.build` в **карантине на уровне конфига** (`config._DEAD_RPC_URLS` +
      `_rpc_env()`). Одного места было мало: URL приезжал ещё и из серверного `.env`,
      который код не контролирует — теперь мёртвое значение из env откатывается к
      проверенному дефолту, а все 33 `RPC_*` читаются через тот же фильтр.
      `RPC_WARM` дефолт → Tenderly (второй бесключевой с потолком getLogs 50k), `RPC_LAVA` → "".
- [x] Серверный `/opt/le-base/.env` обновлён (`RPC_WARM=https://base.gateway.tenderly.co`),
      бэкап `.env.bak.20260828_191622` (паттерн уже в exclude-листе деплоя). Локальный `.env` тоже.
- [x] `workers/price_worker._http_urls` → полноценный список (`_http_poll_urls()`:
      warm → publicnode → Tenderly → blastapi → dRPC → base.org → cold → 1rpc) вместо двух URL,
      **плюс перманентный бан на 410/402/401/403**: такой эндпоинт не «икает», его нет, и
      ротация `(idx+1) % 2` возвращалась ровно в него. 429 намеренно НЕ банится.
- [x] `oracle_tx_worker._ws_lead_watchdog` — свой список живых эндпоинтов с ротацией вместо
      возможно-мёртвого `rpc_logs_pool` (переданный `w3` остаётся первым кандидатом).
- [x] Алерт `ws_lead stuck` переписан: не слать при УСПЕШНОМ re-confirm'е; вместо неверного
      «gate 16 блокировал fires» — реальное последствие с учётом `SUPPORTED_PROTOCOLS`
      (при morpho-only так и пишет, что gate 16 не исполняется), плюс какой именно эндпоинт
      отказал и с какой ошибкой.
- [x] Ярлык `"Lava"` в confirm-цепочке `morpho_gate` (он всё время указывал на `RPC_WARM`,
      чья роль менялась) заменён на честные имена; цепочка расширена Tenderly/dRPC.

### P3. RPC-ёмкость — ✅ КОД / 🔴 ДЕНЬГИ
Живой замер всех провайдеров: `scripts/fixes_2026-08-28/rpc_pool_health.py`
(печатает ИМЯ и статус, URL с ключом — никогда). Результат 2026-08-28 19:0x UTC:

```
✅ publicnode Tenderly blastapi dRPC base.org BlockPI Chainstack Dwellir Infura
   dRPC-key Thirdweb 1rpc Dwellir-2 Zan          (13 живых)
🔴 GetBlock      402  Out of CU                  ← квота
🔴 Thirdweb-key  401  Unauthorized               ← ключ отозван
🔴 Ankr          401  API key disabled           ← ключ отозван
🔴 AllThatNode   429
🔴 Nodereal    -32005 monthly quota
```
- [x] **402/«Out of CU»/monthly-quota/«API key disabled» теперь получают ДЛИННЫЙ кулдаун**
      (1800с, как 401) во всех трёх пулах (`rpc_protocol_pool`/`rpc_cold_pool`/`rpc_logs_pool`) —
      раньше это был обычный 60-секундный кулдаун, и провайдер, у которого кончились деньги,
      каждую минуту снова получал траффик, снова отказывал и снова уводил вызов в ротацию.
      429 по-прежнему короткий: это икота, а не квота.
- [x] Квота больше не тратится впустую на мёртвую ноду (см. P2 — 3 024 полла за 3 часа).
- [ ] **Деньги/ключи (не код):** продлить GetBlock, перевыпустить ключи Thirdweb и Ankr,
      либо выкинуть их из пулов. BlockPI на момент замера ожил сам.
- [ ] Оценить платный пул: при `throttle_wait ≈ 60%` времени admission-цикл 45–58 мин
      правками кода не сжать.

### P4. Корректность — ✅ СДЕЛАНО
- [x] **B1a** `cache.price_cache.set_oracle_pending_price(asset, price, round_id=…)` —
      гейт монотонности раунда: pending-цену больше нельзя перезаписать более СТАРЫМ раундом
      (`get_oracle_pending_stale_drops()` — телеметрия). Класс BUG-DUP-WBTC.
- [x] **B1b** `services/flashblocks_feed` — **курсор по блоку** вместо TTL-дедупа:
      лог из блока ниже уже пройденного отбрасывается независимо от `_SEEN_TTL`
      (`stale_block_drops` в `get_feed_stats`). Курсор сбрасывается, если наблюдаемый блок
      держится ниже дольше 120с (легитимный откат ноды), с явным логом — фид не запирается.
- [x] **B2** `morpho_discovery._filter_and_upsert` → `active_borrowers_ex`, непрочитанные
      **остаются** в скоупинг-карте (fail-closed, как P0-1), в census идут только заведомо
      живые. Плюс явная диагностика: «прочитали всех, долгов нет» ≠ «прочитать не смогли»
      ≠ «резолв рынков не прошёл» — 28.08 `seeded candidate universe: 0` был неотличим от
      нормального нуля.
- [x] **B3** эвикшен **поматочный**: новый `MorphoPositionsFetcher.active_pairs_ex` отдаёт
      `{market_id → активные}`, `_unmap_borrower(borrower, market_id)` снимает только эту пару,
      а `mark_protocol_borrower_inactive` + `evict_borrower` срабатывают ТОЛЬКО когда заёмщик
      не остался ни в одном рынке. Мультирыночный заёмщик (ровно такой был у промаха 28.08:
      cbADA/USDC + cbDOGE/USDC) больше не выпадает целиком на 24 часа.
- [x] **B4 — частично, осознанно.** Полный переход на ключ `(borrower, market_id)` затрагивает
      вотчлист, Position, гейт и фидер целиком — это отдельная работа, и делать её на живом
      инстансе прямо перед попыткой первого файра неправильно. Закрыт конкретный вред:
      фетчер собирает символы ВСЕХ at-risk рынков заёмщика в `record["sensitive_assets"]`
      (+ `at_risk_markets`), фидер регистрирует их в `morpho_asset_index` → тик по коллатералю
      «скрытой» позиции теперь будит заёмщика, и скан перевыбирает худшую. Остаточная
      экспозиция прежняя и ограниченная: `MORPHO_EMERGENCY_AGE_SEC=300`.

## 6. Что проверено и оказалось НЕ проблемой (чтобы не искать заново)

- **Сервис не падал** — `NRestarts=0`, нет трейсбеков, kill-switch не срабатывал.
- **Телеметрия промахов честная** — `missed_liquidations` = независимый ончейн-скан, 8/8.
- **Рынок cbADA скоупится и рефрешится** — наши HF совпадают с blue-api до 4-го знака по 10 заёмщикам.
- **Гипотеза «вели не тот рынок у мультирыночного заёмщика» — опровергнута**: `hf_last=1.1092` это
  постликвидационное состояние cbADA-позиции (сверено с остатком долга/коллатераля в `protocol_borrowers`).
- **Гейт отработал правильно**: до блока 50572467 позиция была НЕ ликвидируема (HF 1.0044),
  фаер по ней был бы гарантированным revert'ом. Ослаблять гейты здесь **нечего и нельзя**.
- **Модель HF (ratio-anchor, P1-2 от 21.08) работает** — DEX-спот cbADA шёл вплотную к оракулу рынка
  (0.2015 против 0.2024 в момент ликвидации, ~0.4 %).

---

## Приложение: воспроизводимые команды

```bash
# SSH (при смене домашнего IP — добавить правило в SG sg-0188d12698d074b0b)
aws ec2 authorize-security-group-ingress --group-id sg-0188d12698d074b0b --region us-east-1 \
  --ip-permissions 'IpProtocol=tcp,FromPort=22,ToPort=22,IpRanges=[{CidrIp=<IP>/32}]'
ssh -i liquidation_engine_base/le-base-key.pem ubuntu@34.228.31.133

# логи (внимание: psql на сервере запускать из /tmp — sudo -u postgres не читает /home/ubuntu)
sudo journalctl -u le-base --since '2026-08-28 15:00' --no-pager | grep -oE '\[[A-Z_]+\]' | sort | uniq -c | sort -rn
cd /tmp && sudo -u postgres psql liquidation_engine_base -x \
  -c "select * from liq_gate_skips order by id desc limit 5;"

# ончейн-скан ликвидаций / истории позиции — скрипты сохранены в репозитории:
#   scripts/forensics_2026-08-28/  (README.md внутри; запуск ./venv/bin/python scripts/forensics_2026-08-28/<файл>)
#     liqscan.py     — все Morpho.Liquidate за диапазон блоков
#     probe3.py      — HF позиции по блокам (архив через base.drpc.org)
#     probe4.py/6.py — BASE_FEED_1 оракула рынка → description() Chainlink-фида
#     probe7.py/8.py — события заёмщика (один рынок / все рынки)
#     census_check.py— покрытие blue-api по рынку
```

**Адреса, добытые в этом разборе (в `.claude/` ещё не занесены):**

| что | адрес |
|---|---|
| Morpho market cbADA/USDC | `0xd7520ad198b497b6eb75bc690268f4597630dbc12e305e9d4105843bab36e41d` |
| его oracle | `0x35D87a743D1F2f7CaFb42D855dC1c5Df857Ce45f` |
| Chainlink **ADA/USD** (proxy / aggregator) | `0x34cD971a092d5411bD69C10a5F0A7EEF72C69041` / `0x540e67A10128A32bD7dEE10067FD6e9c528201d3` |
| Morpho market cbDOGE/USDC | `0x73527ddd796e6d4f48387adaae36f6f3d49d606d7f2a15eb0c931416a58875d8` |
| его oracle | `0xA9D36600Fb9eba7548857e61F836Ec951e3091B2` |
| Chainlink **DOGE/USD** | `0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57` |
| конкуренты в проливе | `0x39B1bC83958973ba5E32b871c0CD9f8F68386ce8`, `0xD12810B19B596347a3AFAC206d3cA65d08594b3f` |
