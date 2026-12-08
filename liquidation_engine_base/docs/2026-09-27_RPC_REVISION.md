# RPC-ревизия le-base после переезда на Lightsail — находки и план по сессиям

> Составлено: 2026-09-27. Код на хосте `c142e306`. Хост — Lightsail `le-base` `100.60.101.139`
> (переезд V8, `2026-09-26_VIRGINIA_COST_PLAN.md`).
> Источники: journald + `logs/engine_2026-09-27.log` за 06:52–10:17 UTC (три старта: DRY 06:52,
> LIVE 07:05, FIX-SVR-SUB-ID 10:14) и замер с прод-хоста скриптом `scripts/rpc_probe_prod.py`
> (только чтение, ключи не печатает).
> Исходная карта — `RPC_MAP_BASE.md` (12.08) — **устарела почти целиком**, её переписываем в R7.
> 🔴 **Alchemy не используем** (решение пользователя; квота кончилась 04.09, платить не будем).
> Цель плана — убрать его из кода и `.env` полностью, а не «задвинуть в хвост».

---

## Статус

| | |
|---|---|
| ✅ R0 | Ревизия (этот документ) |
| 🟡 R1 | `morpho_attack` — вернуть к жизни (🔴 P0, горячий путь) — код готов и проверен перед деплоем (27.09), **ждёт общего деплоя** |
| 🟡 R2 | Пул oracle-логов + preconf-фид отвязать от base.org (🔴 P0) — код готов (27.09), **ждёт общего деплоя** |
| 🟡 R3 | Карантин мёртвых провайдеров во всех списках (🔴 P0) — код готов (27.09), **ждёт общего деплоя** |
| 🟡 R4 | Alchemy — удалить из кода, потом из `.env` (🟡 P1) — шаг 1 (код) готов 27.09, **ждёт общего деплоя**; шаг 2 (`.env`) — после приёмки, по «да» |
| 🟡 R5 | Протокольный пул: голова + RPS — пропускная способность Morpho (🟡 P1) — голова в коде (27.09), **ступени RPS — после общего деплоя** |
| 🟡 R6 | SVR-планировщик: снять 4 req/s с base.org (🟡 P1) — код готов (27.09), **ждёт общего деплоя** |
| 🟡 R7 | Гигиена: ключи в логах, новая `RPC_MAP_BASE.md`, счётчики (🟢 P2) — код готов (27.09), **ждёт общего деплоя** |
| 🟡 R8 | Хвост R7: `oracle_tx_worker` (второй 4-Гц поллер) и cold/logs-пулы сняты с base.org — код готов (27.09), **ждёт общего деплоя** |

**Порядок:** R1 → R2 → R3 → R4 → R5 → R6 → R7. R5 — только после R3: сначала убрать
мёртвых, потом поднимать RPS. R4 — после R3, потому что тоже правит те же списки.

🆕 **Деплой — один, по итогу всех правок документа** (решение пользователя 27.09; исходно
планировали по одной сессии за раз). Следствие для приёмки: метрики сессий будут сняты в одном
состоянии «после», поэтому у каждой сессии состояние «до» надо **записать до общего деплоя**
(как у R1 ниже), а в приёмке смотреть метрики, которые атрибутируются одной сессии по тегу
(`[MORPHO_ATTACK]`, `[ORACLE_AIO]`, `[SVR_SCHED]` …), а не общие счётчики пула
([[feedback-metric-only-exists-in-the-state-it-judges]]). Исключение — R5: ступени RPS по 2 ч
всё равно идут после общего деплоя, через env.

**Правила для всех сессий**
- Перед правкой — свежий `rpc_probe_prod.py` (с `--heavy`, если роль тяжёлая). Провайдеры
  меняются за дни: GetBlock 27.09 в 07:04 отдавал 402, в 10:30 уже работал.
- Проверять **методом самого пути и с прод-машины** ([[feedback-probe-the-path-not-the-chain-id]]):
  тяжёлый `aggregate3` ≠ `eth_blockNumber`, `getLogs` на 500 блоков ≠ на 10k.
- Деплой — rsync по `VIRGINIA.md`, сначала сухой прогон. Замер после рестарта — не раньше
  прогрева admission (~20 мин), steady state ≥2 ч ([[feedback-measurement-discipline-steady-state]]).
- Прод LIVE на реальных деньгах — каждый деплой по явному «да» пользователя.

---

## 1. Что нашли (R0)

### 1.1 Живые и мёртвые провайдеры (замер с прода 27.09 ~10:30 UTC)

Базовый прогон: 5× `eth_blockNumber`, `aggregate3` ×700 лёгких подвызовов, `getLogs` 1k/10k по
Morpho core, `getLogs` на `pending`, 10 параллельных запросов.

| Провайдер | p50 | MC×700 | getLogs 1k / 10k | pending | burst 10 | Вывод |
|---|---|---|---|---|---|---|
| publicnode | 47 мс | ✅ 75 мс | ✅ / ✅ 9 593 | ✅ | 10/10 | 🆕 **getLogs теперь работает** (в коде записано «403, для логов не годится») |
| Chainstack | 50 мс | ✅ 100 мс | 403 / 403 | ✅ | 10/10 | тяжёлые чтения — лучший; логов нет на плане |
| dRPC-key | 40 мс | ✅ 93 мс | 400 / 400 | ✅ | 10/10 | тяжёлые чтения; логи — нет |
| GetBlock | 41 мс | ✅ 61 мс | ✅ / E-32062 | ✅ | 10/10 | квота плавает (402 в 07:04) |
| Infura | 55 мс | ✅ 79 мс | ✅ / ✅ 9 600 | 429 | 7/10 | логи до 10k ✅, пачку держит плохо |
| mainnet.base.org | 52 мс | ✅ 96 мс | ✅ / **413** | ✅ | 10/10 | 🔴 **тяжёлые: 2 подряд, дальше 429** (см. 1.2) |
| mainnet-preconf | 55 мс | ✅ | ✅ / 413 | ✅ | 10/10 | единственный preconf |
| blastapi | 53 мс | ✅ 71 мс | 400 / 400 | ✅ | 10/10 | тяжёлые: 14/15 |
| Tenderly | 65 мс | ✅ 264 мс | **429 / 429** | 429 | 10/10 | 🔴 перегружен: первый в пулах логов и oracle-логов, `RPC_WARM` |
| dRPC (free) | 68 мс | ✅ | 400 / 400 | ✅ 312 мс | 10/10 | тяжёлые: 429 на первом же вызове |
| Zan | 1 030 мс | ✅ 2 с | ✅ 1.8 с / 400 | ✅ 1 с | 10/10 | живой, но медленный — только хвост |
| **Ankr** | — | — | — | — | 0/10 | ❌ **401** |
| **Thirdweb-key** | — | — | — | — | 0/10 | ❌ **401** |
| **BlockPI** | — | — | — | — | 0/10 | ❌ **402** |
| **Tatum** | — | — | — | — | 0/10 | ❌ **402** |
| **Dwellir ×2** | — | — | — | — | 0/10 | ❌ **403** |
| **BlockReq** | — | — | — | — | 0/10 | ❌ **403** |
| **AllThatNode** | — | — | — | — | 0/10 | ❌ **429 на всё** — квоту выжег наш oracle-луп (1.3) |
| **Nodereal** | — | — | — | — | 0/10 | ❌ 429, квота |
| **1rpc** | — | — | — | — | 0/10 | ❌ `-32001 usage limit` |
| **Thirdweb** (free) | — | — | — | — | 0/10 | ❌ 429 |
| Lava | — | — | — | — | — | пуст с 28.08 (410 Gone, в `_DEAD_RPC_URLS`) |
| Alchemy | — | — | — | — | — | не используем; WSS «Could not connect» на каждом старте |

**Итог: из 20 провайдеров пулов живы 10, из них по-настоящему свободных и быстрых — publicnode,
Chainstack, dRPC-key, GetBlock, Infura.** base.org, Tenderly, dRPC и blastapi живы, но отдают 429
под нашей же нагрузкой.

### 1.2 🔴 `morpho_attack` не работает с 28.08

`workers/morpho_attack_refresh.py` раз в 8 с перечитывает до 60 near-liq позиций (HF<1.1) —
свежесть именно тех заёмщиков, которых мы собираемся ликвидировать.

- Эндпоинт: `services/rpc_protocol_pool.py:177`
  `_ATTACK_URL_CANDIDATES = [RPC_LAVA, RPC_NATIVE]`. `RPC_LAVA` пуст с 28.08 → **один
  кандидат, `mainnet.base.org`**; `get_attack_w3(rotate=True)` возвращает его же.
- Проход = `_read_market_states` (один `aggregate3` на все 343 рынка, 686 подвызовов, 143 КБ
  calldata) + по одному `aggregate3` на каждый рынок с кандидатами.
- Замер тем же вызовом (`--heavy`): 3 раза с паузой 1.5 с — base.org ✅✅✅; **15 раз подряд —
  base.org 2/15**, publicnode 15/15, Chainstack 15/15, blastapi 14/15.
- Любое исключение в `fetch_multi_user_positions_ex` → весь проход выброшен (`results = {}`),
  ротация на тот же узел, **в лог ничего** (печатает только пул: `[RPC_PROTOCOL_POOL] base.org
  error … подряд N`, потому что `_provider_index_for` находит пулового base.org по URL).
- Лог: **ровно 75 таких строк за каждые 10 мин** (600/8 = 75), 07:20–10:10 без исключений.
  Значит, **каждый** проход обрывается.
- На Virginia было то же самое: `off[base.org:56 928/2]` за 125 ч ≈ 7.6/мин (план 26.09 держал
  это как «сильную улику», теперь доказано).

Следствие: near-liq позиции обновляются только общим MORPHO_REFRESH (HOT-каденция, упирается в
3 rps пула, см. 1.4) и событиями. Воркер, который должен держать их свежими, месяц работал вхолостую.

### 1.3 🔴 Oracle-логи (`oracle_logs_loop`, 4 Гц) выжигают квоты по очереди и тянут за собой preconf

`workers/sniper_oracle.py` `_ORACLE_LOGS_URL_POOL`: Tenderly → base.org → Ankr → BlockPI → Lava(пуст)
→ dRPC → AllThatNode → Thirdweb-key. **4 из 7 мёртвы.** Поллинг `getLogs` + `blockNumber` каждые 0.25 с.

Хронология 27.09 (UTC):
| время | событие |
|---|---|
| 07:14:24 | Tenderly 429 → base.org |
| 07:17:19–07:17:38 | base.org медленный → Ankr 401 → BlockPI 402 → dRPC → AllThatNode: **~19 с без oracle-логов** |
| 07:17:38–09:36:34 | сидит на AllThatNode (~2 ч 19 мин × 4 Гц ≈ 33k+ вызовов) |
| 09:36:34 | AllThatNode 429 — **квота выжжена** (замер в 10:30: 429 на всё) → Thirdweb-key 401 → Tenderly |
| 09:40:10 | Tenderly медленный (3.6 с) → **base.org** |
| **09:40:15** | первый `[FLASHBLOCKS] poll error` — все три источника preconf-фида падают в одном тике |
| 09:40–10:14 | ~6 сбоев preconf в минуту (`preconf_ep … /167` к 10:08), до 09:40 — единичные |

Гипотеза: `mainnet-preconf.base.org` и `mainnet.base.org` делят лимит на IP, и 4 Гц getLogs
oracle-лупа съедают его у preconf-фида. **Доказано только совпадением по времени** (5 с).
Проверка в R2: после переноса лупа с base.org сбои preconf должны уйти.

Побочно: сам preconf-фид в фолбэке идёт на `mainnet.base.org`, то есть в тот же лимит.

### 1.4 🟡 Протокольный пул упирается в свой троттлинг

Heartbeat `[MORPHO_REFRESH]` 08:08–10:08: `rpc=147–189 in 50s`, `throttle_wait=41.9–53.9s`
(окно 50 с), `cycle≈44–56 мин`, `lag≈3 070–3 800 с`. Для сравнения, Virginia 26.09: 67–81 мин.

- Бюджет `PROTOCOL_POOL_RPS=3` на весь пул — эмпирика с Arbitrum (arb1 CDN), под Base не
  калибровалась (это было записано ещё в `RPC_MAP_BASE.md` 12.08).
- Нагрузка раскладывается round-robin по первым 4 **живым** (`_SPREAD_N=4`): publicnode,
  Tenderly, blastapi, dRPC — три последних и отдают 429 (dRPC 130 строк за 3 ч,
  `off[dRPC:89/125, blastapi:3/135]`). Лучшие по тяжёлым чтениям — Chainstack на [8],
  dRPC-key на [15].
- При 5 устойчивых провайдерах в голове 3 rps — ~0.6 rps на каждого, это кратно ниже их реального
  потолка (15/15 подряд у Chainstack и publicnode).

### 1.5 🟡 SVR-планировщик держит base.org на ~4 req/s

`workers/svr_apply_scheduler.py:465` `_urls = [RPC_NATIVE, RPC_WARM, RPC_LAVA, RPC_TENDERLY]`,
`getLogs` + `blockNumber` раз в 0.5 с, плюс `getAssetPrice` раз в 0.15 с в тесном окне и
warm-обновление раз в 5 с. Это постоянный фон в тот же лимит base.org, что у preconf и attack.

Не RPC, но видно рядом: `stats` 10:11 — `scheduled 53, applied_fired 0, timeouts 53,
uncertain_windows 53`. Проверка «цена применилась» идёт через `AaveOracle.getAssetPrice`, а
Morpho читает свои экземпляры фидов (cbADA/cbXRP/cbDOGE в AaveOracle нет вообще). Будит Morpho
по cutoff/unlock она исправно (`morpho_wakes 54`), но applied-путь пустой по построению.
**Отдельная задача, в этот план не входит** — записано, чтобы не потерять.

### 1.6 🟡 Alchemy всё ещё в `.env` и в коде — и просто стереть нельзя

На проде: `RPC_RECEIPT` = Alchemy HTTP, `WS_ORACLE` = Alchemy WSS.
- Каждый старт: `[ORACLE_AIO] price_feed_loop: alchemy → кулдаун 300s (Could not connect)` —
  **~25 с без WS-цен** (06:52:57 → 06:53:22, 10:15:10 → 10:15:35), потом Chainstack.
- 🔴 **Ловушка:** пустой `WS_ORACLE` в `.env` **молча выключит два воркера**:
  - `workers/sniper_oracle.py:1399` — `if not WS_ORACLE: … skipping` → `price_feed_loop` не стартует;
  - `main.py:1000` — `_ws_alive = … and bool(WS_ORACLE)` → `morpho_ws` без супервизора.
  Остальные WS-воркеры уже гейтятся по пулу `services/ws_endpoint_pool.candidates()`.
- Alchemy в цепочках: `ws_endpoint_pool.candidates()` (первым), `morpho_gate` confirm-цепочка,
  `receipt_collector` (последним), `svr_apply_scheduler` newHeads (последним),
  `morpho_rbf.py:78` (`RPC_RECEIPT or RPC_NATIVE` — **первым**, RBF-путь),
  `compound_ws_discovery`/`borrow_scanner` (Compound/Aave выключены), `main.py` метки.

### 1.7 🟢 Прочее
- В journald попадают **полные URL с ключами** (`[ORACLE_AIO] block_number error: 401 … url=URL('https://rpc.ankr.com/base/<ключ>')`,
  так же BlockPI и Thirdweb-key). Ключи мёртвые, но утечка — по построению.
- `[SVR_SCHED] bootstrap … failed: 429 mainnet.base.org` на каждом старте (7 активов) — тот же лимит.
- `[PRICE] ONCHAIN_RATIO_FAIL` weETH/wstETH (429 base.org, `price_worker.py:1208` — только
  `RPC_NATIVE`) и rETH (`BadFunctionCallOutput` — похоже на неверный адрес, не RPC).
- `[UNI_WS] getPool error … return data b''` по всем парам — вне RPC-плана, проверить отдельно.

---

## 2. Сессии

### R1 · `morpho_attack` — вернуть к жизни 🔴 P0

**Цель:** near-liq позиции реально перечитываются раз в 8 с.

Код:
1. `services/rpc_protocol_pool.py` — `_ATTACK_URL_CANDIDATES` = Chainstack → publicnode →
   dRPC-key (порядок уточнить по `--heavy` в день правки; base.org и blastapi — не сюда).
2. `workers/morpho_attack_refresh.py`:
   - ошибка прохода → лог с именем эндпоинта (с троттлингом, как `[FLASHBLOCKS] poll error #N`)
     и ротация на **другой** узел;
   - счётчики `sweeps / ok / failed / published` и строка `[MORPHO_ATTACK]` в heartbeat.
     Без счётчика «работает» не отличить от «молчит» — именно так воркер потерялся на месяц.
3. Тест: при исключении fetcher'а следующий проход идёт на другой URL; счётчик `failed` растёт.

Приёмка (≥2 ч steady state):
- строк `[RPC_PROTOCOL_POOL] base.org error … подряд` от attack-воркера — **0** (было 75/10 мин);
- `[MORPHO_ATTACK]` heartbeat: `failed/sweeps` < 5%, `published` > 0;
- `off[base.org:…]` в `[MORPHO_REFRESH]` перестаёт расти ~7.5/мин.

Откат: вернуть список кандидатов (одна строка).

**Сделано 27.09 (код, не задеплоено):**
- Замер `--heavy` с прода 27.09 перед правкой: 15/15 подряд — Chainstack, publicnode, dRPC-key,
  GetBlock (и blastapi, dRPC, Zan); Infura 12/15, Tenderly 5/15, `RPC_COLD`=base.org 1/15,
  preconf 0/15. Кандидаты: **Chainstack → publicnode → dRPC-key → GetBlock** (резерв).
- `rpc_protocol_pool`: `_ATTACK_URL_DEFS` с именами, `attack_endpoint_name()`.
- 🆕 Не было в плане: ошибки attack-клиента **больше не атрибутируются пулу**. Фетчер зовёт
  `on_protocol_429(e, w3)`, пул матчит по URL — после перевода на Chainstack воркер начал бы
  остужать Chainstack пула. Теперь attack-клиенты в `_attack_clients` → `foreign_errors`.
- `morpho_attack_refresh`: проход вынесен в `_sweep()`; ошибка → ротация на другой узел +
  `[MORPHO_ATTACK] sweep error #N on <ep>` (первые 5, дальше каждая 20-я); heartbeat раз в 300 с:
  `[MORPHO_ATTACK] 300s: sweeps= ok= failed= (%) published= liq= evicted= held= rot= | ep=`.
- Тест `tests/test_morpho_attack_r1_2026_09_27.py` (5); весь набор 805 passed.

⚠️ **Приёмка — поправка.** Строки `[RPC_PROTOCOL_POOL] base.org error` и рост `off[base.org:…]`
исчезнут **по построению** (атрибуция снята), даже если воркер продолжит падать — это не
доказательство. Главная метрика — `[MORPHO_ATTACK]` heartbeat. Её «до» в текущем коде не
печатается; состояние «до» установлено по пулу: 75 оборванных проходов из 75 за 10 мин = **100% failed**.
После деплоя смотреть: `failed/sweeps` < 5%, `published` > 0, `sweep error` — единичные, и
`foreign=` в `[MORPHO_REFRESH]` не растёт ~7.5/мин (туда теперь падают ошибки attack-пути).

**Проверка перед деплоем, 27.09 ~11:00 UTC (код на хосте `c142e306`, рестарт 10:14):**
- Локально: `pytest` 805 passed, `import main` чисто. `_provider_index_for → None` — штатный
  контракт «чужой клиент» (`foreign_errors`), не новый код-путь.
- Серверный `.env`: `RPC_CHAINSTACK`, `RPC_DRPC_KEY`, `RPC_GETBLOCK` заданы; `RPC_PUBLICNODE`
  не задан → берётся дефолт `config.py` (`base-rpc.publicnode.com`). Все 4 кандидата будут.
- `rpc_probe_prod.py --heavy` с прода (через stdin, на хост не копировали): Chainstack,
  publicnode, dRPC-key — 15/15; **GetBlock — 402 на всё** (квота снова кончилась).
  GetBlock — 4-й, резерв: ротация дойдёт до него только после трёх подряд обрывов и потеряет
  один проход. Не меняли; если к общему деплою GetBlock всё ещё 402 — заменить на blastapi
  (15/15 в этом замере) или убрать. Прочее: `RPC_COLD`=base.org 0/15, preconf 0/15 (429),
  Tenderly 14/15, Infura 11/15.
- Состояние «до» (journald, 10 мин до 10:53): `[RPC_PROTOCOL_POOL] base.org error` — **75**
  (= 100% attack-проходов), `[MORPHO_ATTACK]` heartbeat — нет (в коде его ещё нет),
  `[FLASHBLOCKS] poll error` — 59 (для R2), `[MORPHO_REFRESH]` `rpc=171 in 50s,
  throttle_wait=45.9s, cycle≈43.5m` (для R5).
- `rsync -avn` — едут ровно R1-файлы + доки + `rpc_probe_prod.py`, удалений нет.

### R2 · Пул oracle-логов + preconf-фид отвязать от base.org 🔴 P0

**Цель:** oracle-логи не выжигают чужие квоты и не делят лимит с preconf.

Код:
1. `workers/sniper_oracle.py` `_ORACLE_LOGS_URL_POOL` — только проверенные на `getLogs` с прода:
   publicnode → Infura → GetBlock → Tenderly; **base.org — последним или вовсе убрать**;
   убрать Ankr, BlockPI, AllThatNode, Thirdweb-key, Lava. Перед правкой — замер `getLogs` на
   `_MAX_SCAN_RANGE` (500 блоков) при 4 Гц хотя бы 10 мин на каждом кандидате.
2. Ротация лупа: мёртвый (401/402/403) → долгий кулдаун, а не «следующий по кругу через 3 с»
   (сейчас 19 с слепоты на обход трёх мёртвых).
3. Подумать над каденцией 0.25 с: WS-подписка `price_feed_loop` через Chainstack уже даёт
   `AnswerUpdated` push'ем. Если HTTP-луп — только резерв, ему хватит 1 с, пока WS жив.
   Решение — по замеру, какой путь первым видит раунд (`[FLASHBLOCKS] oracle_preconf` vs WS vs логи).
4. `services/flashblocks_feed.py` фолбэки preconf: `mainnet.base.org` заменить на publicnode →
   Chainstack (оба отдают `pending`, 44–52 мс).

Приёмка:
- `[FLASHBLOCKS] poll error` — фон как 07:00–09:40 (≈2 за 10 мин), а не 60 за 10 мин;
- `preconf_ep`: у `mainnet-preconf` err не растёт вместе с остальными;
- `[ORACLE_AIO] oracle_logs_loop → rotating` — нет обходов через 401/402;
- ни один провайдер не уходит в квоту за сутки (повторный `rpc_probe_prod.py` через 24 ч).

Откат: вернуть список и фолбэки.

**Сделано 27.09 (код, не задеплоено):**

Замер с прода перед правкой (11:00–11:30 UTC, всё только чтение, через stdin):
- `rpc_probe_prod.py`: GetBlock снова **402**, Tenderly — 429 уже на простых вызовах и пачке
  (7/10), Infura 8/10. base.org на `mainnet`-вызовах — **429 на всё** в момент, когда на нём
  сидел oracle-луп (с 10:22).
- getLogs AnswerUpdated по 7 агрегаторам, окна 3 / 50 / 500 блоков: publicnode 52/53/53 мс,
  Tenderly 93/100/131, Chainstack 56/59/**403**, blastapi 51/**400**/400 (потолок 10 блоков),
  dRPC-key 498/166/400, Infura 67/55/**429**. Окно 500 (догонялка после паузы) держат только
  publicnode и Tenderly.
- 🆕 **Точный вызов preconf-фида** (`getLogs pending/pending`, 11 адресов, 4 топика), 20 раз:
  **publicnode — ReadTimeout 20/20** (его фолбэк не работал никогда: `preconf_ep base-rpc=0/237`),
  Chainstack 20/20 p50 10 мс, blastapi 20/20 p50 18 мс, dRPC-key 4/20 (408),
  mainnet-preconf 6/20 (**429** — лимит выжжен лупом на base.org).
- 🆕 Chainstack и blastapi отдают **настоящий флешблок**: pending = latest+1, число tx внутри
  блока растёт синхронно с mainnet-preconf (37→62→73→82), `getLogs(pending)` по USDC Transfer —
  те же логи тех же блоков (Chainstack на тике даже на шаг раньше).
- 🆕 `eth_call@pending` (Multicall3.getBlockNumber) у всех узлов даёт неоднозначный номер
  (pending < latest), mainnet-preconf — `-32016`. То есть **confirm-звено (`eth_call@pending`) этим
  замером не проверено** — см. «Не тронуто» ниже.

Код:
1. `sniper_oracle._ORACLE_LOGS_URL_POOL` = ~~publicnode → Tenderly → Chainstack → blastapi →
   dRPC-key → Infura~~ → **blastapi → Chainstack → publicnode → Tenderly → dRPC-key → Infura**
   (поправка по soak ниже). base.org убран совсем (лимит общий с preconf); Ankr, BlockPI, Lava,
   AllThatNode, Thirdweb-key, бесключевой dRPC — убраны. Голова — бесключевые узлы: 4 Гц на
   ключевом = квота за часы (AllThatNode).
2. Ротация: кулдаун URL по классу отказа — 401/402/403/410/«usage limit» → **900 с**, 429/-32016 →
   60 с, прочее/медленный → 15 с; следующий берётся вне кулдауна. На `block_number` мёртвый узел
   ротируется **с первой ошибки** (было: только 429, иначе 3 ошибки подряд). Класс определяется по
   тексту без URL (hex-ключ в пути мог дать ложное «403»).
3. 🆕 **Возврат к голове**: сидя не на [0], раз в 60 с луп пробует первый остывший URL пула. Без
   этого он оставался на любом резерве, пока тот не упадёт (AllThatNode — 2 ч 19 мин).
4. 🆕 Не было в плане: **5 минут без oracle-логов после каждого рестарта**. 27.09 луп стартовал
   в 10:14:50 с пустой картой агрегаторов, общий резолвер получил 7 агрегаторов в 10:15:20, а луп
   перечитал карту только в 10:20:00 (`_AGG_REFRESH_SEC=300`). Теперь, пока карта пуста, общая
   карта (без RPC) смотрится каждый тик, собственный резолв — раз в 30 с.
5. 🆕 `_ONCHAIN_READ_URL` (sentinel / poll_fire / maintenance) = ~~publicnode~~ **Chainstack** (поправка ниже) вместо base.org:
   sentinel опрашивает его каждые 15 мс ровно в горячую секунду, когда preconf нужнее всего.
   Довод «base.org свежее сторонних» замер не подтвердил — latest совпадает блок-в-блок.
6. `flashblocks_feed._preconf_urls()` = mainnet-preconf → **Chainstack → blastapi**, из нового
   `config.RPC_FLASHBLOCKS_FEED_FALLBACKS` (env-переопределение через запятую).
7. Логи: URL → хост в `[ORACLE_AIO] … rotating`, `block_number error`, `get_logs: весь пул`,
   `[FLASHBLOCKS] feed worker started` и `poll error` — в пул вошли ключевые узлы, ключ в пути.
   Стартовая строка лупа печатает порядок пула хостами.
8. `preconf_ep` в `[MORPHO_REFRESH]`: имя источника — по провайдеру (`chainstack=`, `blastapi=`);
   по первой метке хоста оба были бы `base-mainnet=`. `mainnet-preconf=` сохранён — ряд с 02.09.
9. Тесты `tests/test_rpc_r2_2026_09_27.py` (17, в т.ч. поведение лупа на фейковом AsyncWeb3:
   мёртвый узел — одна попытка и 900 с кулдауна; возврат к голове; подхват общей карты);
   два теста 03.09 обновлены (publicnode теперь голова, а не «вне пула»). Весь набор **822 passed**.

🔴 **Поправка того же дня (коммит после `5669625d`) — soak с прода, ровно паттерн лупа
(4 Гц `blockNumber`+`getLogs` по 7 агрегаторам, 10 мин, стоп после 10 ошибок):**

| узел | ok / вызовов | p50 | ошибки | итог |
|---|---|---|---|---|
| blastapi | **4187/4187** | 18 мс | — | ✅ 10 мин |
| Chainstack | **4493/4493** | 8 мс | — | ✅ 10 мин (ключ) |
| publicnode | 1171/1181 | 17 мс | 429 ×8, `-32602 block range extends beyond current head` ×2 | ❌ стоп на 170 с |
| Tenderly | 94/104 | 43 мс | 429 ×10 | ❌ стоп на 18 с |
| dRPC-key | 111/121 | 5 мс | 408 ×10 | ❌ стоп на 47 с |

Первый вариант R2 ставил головой publicnode (по одиночным вызовам он был лучшим) — под 4 Гц
он не держит, а его реплики расходятся (blockNumber с одной, getLogs на другую → «range beyond head»).
Исправлено: **пул лупа = blastapi → Chainstack → publicnode → Tenderly → dRPC-key → Infura**;
publicnode/Tenderly остаются ради догонялки (окно 500, у blastapi потолок 10 блоков, у Chainstack ~50).
`_ONCHAIN_READ_URL` (sentinel, опрос каждые 15 мс) = **Chainstack** (p50 8 мс под нагрузкой;
sentinel редкий — 64 подтверждения за 5 ч LIVE, квоте не опасно).
Совместный замер 5 мин (для R6): blastapi под лупом 4 Гц **и** SVR 2 Гц одновременно — 3194/3194;
publicnode под одним SVR 2 Гц — 3× `range beyond head`, 429 нет.

First-seen раунда (20 мин, пойманы 2 раунда): **pending-флешблок (Chainstack) первым оба раза**,
WS (Chainstack) — +0.91 с и +2.00 с. HTTP-луп по построению подтверждает sealed-блок, то есть не
раньше WS. Выборка мала (2 раунда за 20 мин — периметр обновляется редко).

**Не тронуто (осознанно):**
- Каденция 0.25 с (п. 3 плана). Довод «луп выжигает квоту» снят переносом головы на бесключевой
  blastapi, который 4 Гц держит (в т.ч. вместе с SVR). Снижать до 1 с имеет смысл, только если
  после деплоя blastapi начнёт отдавать 429 — тогда это первый рычаг (одна константа
  `ORACLE_TX_SCAN_SEC`), но только пока жив WS; по first-seen HTTP-луп — резерв, а не первый путь.
- confirm-цепочка `morpho_gate` читает прежний `RPC_FLASHBLOCKS_PRECONF_URLS` (preconf →
  base.org → publicnode) — её звено `eth_call@pending`, и замер его не проверил. Отдельный
  вопрос (кандидат в R3/R6): те же base.org-лимит и publicnode-таймауты, вероятно, бьют и по confirm.

Состояние «до» (journald, 60 мин до 11:03 UTC, код `c142e306`):
- `[FLASHBLOCKS] poll error` по 10-минуткам: 50 / 0 / 58 / 60 / 59 / 61;
- `preconf_ep=base-rpc=0/237, mainnet-preconf=8749/238, mainnet=79/237`;
- `oracle_logs_loop → rotating` — 1 (10:22:53, Tenderly 429 → base.org; дальше сидит на base.org);
- старт 10:14:50: `monitoring 0 aggregators` → `aggregator map → 7 feeds` в 10:20:00.

Приёмка — поправки:
- `[FLASHBLOCKS] poll error` ≈ фон (≤5 / 10 мин), а не ~60; `preconf_ep`: у `chainstack`/`blastapi`
  ok растёт, а `err` у mainnet-preconf не растёт вместе с остальными в одном тике.
- `oracle_logs_loop started … pool=6 URLs: base-mainnet.public.blastapi.io → …`; сразу за стартом —
  `aggregator map → 7 feeds (shared)` в первые ~30 с.
- `rotating` — только в хосты пула, ни одного 401/402; после ухода с головы — `возврат к
  голове пула` в пределах минуты.
- через 24 ч `rpc_probe_prod.py`: blastapi/publicnode/Tenderly без 429, AllThatNode — перемерить для R3.

### R3 · Карантин мёртвых провайдеров во всех списках 🔴 P0

**Цель:** 10 мёртвых провайдеров не участвуют ни в одной ротации.

Сейчас мёртвые сидят в: `rpc_cold_pool`, `rpc_protocol_pool`, `rpc_logs_pool`, `sniper_oracle`
(R2), `position_breakdown_worker._WARM_POOL_URLS`, `sniper_broadcast` (fallback-тир),
`morpho_gate` confirm-цепочка (BlockPI, Ankr).

Код:
1. `config.py`: к `_DEAD_RPC_URLS` добавить **карантин по хосту** (`_DEAD_RPC_HOSTS`) с датой и
   причиной на каждой строке — у ключевых URL в пути ключ, точное совпадение не сработает.
   Тот же принцип, что с Lava: переживает серверный `.env`, возврат = удалить строку.
   В карантин: `rpc.ankr.com`, `8453.rpc.thirdweb.com`, `base.rpc.thirdweb.com`,
   `base.blockpi.network`, `base-mainnet.gateway.tatum.io`, `api-base-mainnet-archive.n.dwellir.com`,
   `base-rpc.blockreq.com`, `base-mainnet.g.allthatnode.com`, `open-platform.nodereal.io`, `1rpc.io`.
   AllThatNode — ⚠️ квота, а не мёртвый ключ: после R2 перемерить через сутки, вернуть, если ожил.
2. Стартовая строка `[CONFIG] quarantined: …` — список того, что выключено, одной строкой.
3. Тест: `_rpc_env` для URL на карантинном хосте возвращает пусто; пулы собираются без них.

Приёмка: карты провайдеров на старте (`── Cold/Protocol/getLogs Provider Map ──`) без
карантинных; в логе нет 401/402/403; `rpc_probe_prod.py` — все оставшиеся ✅.

Откат: удалить строки карантина.

**Сделано 27.09 (код, не задеплоено):**
- Перед правкой — `rpc_probe_prod.py` с прода 11:00 UTC: все 10 по-прежнему 0/10 (Ankr 401,
  Thirdweb-key 401, Thirdweb 429, BlockPI 402, Tatum 402, Dwellir ×2 403, BlockReq 403,
  AllThatNode 429, Nodereal 429, 1rpc -32001).
- `config._DEAD_RPC_HOSTS` — хост → «причина, дата»; `_is_dead_rpc` проверяет и URL, и хост.
  Все пулы берут URL из `config.RPC_*` через `_rpc_env`, поэтому мёртвые выпали из cold/protocol/
  logs-пулов, breakdown, broadcast-тира и confirm-цепочки **без правки самих пулов**.
- 🆕 Не было в плане: прежний `_rpc_env` при карантине печатал `{key}={raw}` — **полный URL с
  ключом** в journald на каждом старте. Теперь одна строка
  `[CONFIG] quarantined N: RPC_ANKR(rpc.ankr.com→∅), …` — имя переменной и хост.
- Env-списки мимо `_rpc_env` — `RPC_RECEIPT_URLS` (receipt_collector) и `MORPHO_CONFIRM_RPC_URLS`
  (morpho_gate) — фильтруют карантинные хосты сами. WSS-пул карантинных хостов не содержит
  (Alchemy — R4).
- Тесты `tests/test_rpc_r3_quarantine_2026_09_27.py` (18): `_rpc_env` для ключевого URL на
  мёртвом хосте → пусто / живой дефолт; ни один модуль пулов и ни одно звено confirm не содержит
  карантинный хост; строка старта без ключа. Весь набор **840 passed**.
- Локально (`.env` с теми же ключами): `quarantined 11` — 10 хостов, Dwellir двумя переменными.

### R4 · Alchemy — удалить из кода, потом из `.env` 🟡 P1

**Цель:** ни одной ссылки на Alchemy в рабочих путях, `.env` без Alchemy, ничего не выключилось.

Шаг 1 — код (деплой без правки `.env`):
1. `workers/sniper_oracle.py:1399` и `main.py:1000` — гейт по `ws_endpoint_pool.candidates()`,
   а не по `WS_ORACLE` (как уже сделано в `price_worker`/`morpho_ws_discovery`).
2. `services/ws_endpoint_pool.candidates()` — Chainstack первым, дальше dRPC, Zan; `WS_ORACLE`
   убрать из дефолтной последовательности.
3. `workers/morpho_rbf.py:78` — `RPC_RECEIPT or RPC_NATIVE` → цепочка `receipt_collector`
   (Chainstack → publicnode → blastapi). Сейчас RBF-путь **первым** шёл бы в Alchemy.
4. `morpho_gate` confirm-цепочка, `receipt_collector._receipt_urls`, `svr_apply_scheduler`
   newHeads — убрать `RPC_RECEIPT`/`WS_ORACLE`-Alchemy.
5. `config.py`: `RPC_RECEIPT`, `WS_ORACLE`, `RPC_FLASHBLOCKS_PRECONF_WS` — комментарии «платный
   Alchemy» → «не используется»; `attack_window_refresh_worker`, `flashblocks_feed` — докстринги.
   Compound/Aave-ветки (`compound_ws_discovery`, `borrow_scanner`) — только если трогаем, они выключены.
6. Тест: при пустых `WS_ORACLE`/`RPC_RECEIPT` стартуют `price_feed_loop` и `morpho_ws` (под
   супервизором), receipt/RBF берут URL из цепочки.

Шаг 2 — `.env` на проде (после приёмки шага 1, по явному «да»): бэкап `.env.bak.<дата>`,
удалить `RPC_RECEIPT`, `WS_ORACLE`, `RPC_FLASHBLOCKS_PRECONF_WS`, рестарт. Локальный `.env` — так же.

Приёмка: на старте нет строк `alchemy`; `price_feed_loop: WS subscribed via chainstack` без
25-с паузы; `[MAIN]` поднимает `morpho_ws`; `grep -ri alchemy` по рабочим модулям — только история.

Попутно (за пользователем): ключ Alchemy лежит в git (`scripts/results_rpc_stress_test/*.txt`) —
после удаления из `.env` ключ можно просто отозвать в кабинете, ротировать не нужно.

**Сделано 27.09 — шаг 1 (код, не задеплоено):**
- 🆕 Иначе, чем в плане: **Alchemy-хост `base-mainnet.g.alchemy.com` в карантине R3**
  (`_DEAD_RPC_HOSTS`), `WS_ORACLE` теперь читается через `_rpc_env`. Следствие: `RPC_RECEIPT`,
  `WS_ORACLE`, `RPC_FLASHBLOCKS_PRECONF_WS` **пусты сразу после деплоя, даже при старом
  серверном `.env`** — ни один путь в Alchemy не ходит, и шаг 2 становится уборкой, а не
  переключением. Строка старта: `[CONFIG] quarantined 14: WS_ORACLE(base-mainnet.g.alchemy.com→∅), …`.
- Ловушка §1.6 снята: `sniper_oracle.price_feed_loop` больше не выходит на пустом `WS_ORACLE`
  (гейт — по пулу, он там уже был ниже); `main.py` ставит `morpho_ws` под супервизор по
  `ws_endpoint_pool.candidates()`.
- `ws_endpoint_pool.candidates()`: Chainstack → dRPC → Zan, `WS_ORACLE` из дефолта убран,
  карантинные хосты отфильтрованы (и в `WS_ORACLE_URLS` из env).
- `morpho_rbf._nonce_consumed`: вместо `RPC_RECEIPT or RPC_NATIVE` (Alchemy **первым**) —
  цепочка `receipt_collector._receipt_urls()`, две попытки.
- Убран Alchemy из: confirm-цепочки `morpho_gate`, `receipt_collector._receipt_urls`,
  newHeads-кандидатов `svr_apply_scheduler`. Комментарии `config.py` у трёх переменных —
  «НЕ используется».
- Попутно: `[UNI_WS] using isolated WS (…)` печатал `url[:50]` — хост Chainstack WSS + ~16
  символов ключа. Теперь только хост.
- Не тронуто: Compound/Aave-ветки (`compound_ws_discovery`, `borrow_scanner`, `debt_burn_scanner`) —
  выключены, `WS_ORACLE` там теперь просто пуст; докстринги с историей Alchemy.
- Тесты `tests/test_rpc_r4_no_alchemy_2026_09_27.py` (9): карантин хоста; пустые переменные;
  WS-пул без Alchemy и с Chainstack первым; `price_feed_loop` при пустом `WS_ORACLE` доходит до
  выбора эндпоинта; `main` супервизирует по пулу; confirm/receipt без Alchemy; RBF — второй узел
  при отказе первого. Тест 04.09 «Alchemy задвинут, но не удалён» снят. Весь набор **848 passed**.

Приёмка шага 1 (после общего деплоя): на старте нет `price_feed_loop: alchemy → кулдаун 300s`
и 25-с паузы — сразу `WS subscribed via chainstack`; `[MAIN]` поднимает `morpho_ws`
(в `[SUPERVISOR]` он есть); `ws=` в `[MORPHO_REFRESH]` без `alchemy=`.

### R5 · Протокольный пул: голова + RPS 🟡 P1

**Цель:** цикл admission с 44–56 мин до ≤20 мин без роста 429.

Код/конфиг (после R3):
1. `rpc_protocol_pool._PROVIDER_DEFS` — голова по `--heavy`: Chainstack, publicnode, dRPC-key,
   GetBlock/Infura. Tenderly/blastapi/dRPC/base.org — хвост.
2. `PROTOCOL_POOL_RPS` через env: 3 → 5 → 8 ступенями, каждая ступень ≥2 ч steady state.
3. Проверить, что `morpho_attack` (R1) и протокольный пул не сходятся на одном провайдере
   первым номером — развести (attack на Chainstack, пул начинает с publicnode, или наоборот).

Приёмка на каждой ступени (сравнивать **оба** состояния, [[feedback-metric-only-exists-in-the-state-it-judges]]):
`rpc in 50s` растёт пропорционально, `throttle_wait` падает, `cycle≈` падает, `off[…]` не растёт
быстрее, чем до ступени; CPU в рамках burst-бюджета Lightsail (`BurstCapacityPercentage` не к 0).

Откат: `PROTOCOL_POOL_RPS=3` в env.

**Сделано 27.09 (код, не задеплоено):**
- RPS и ширина раскладки уже настраиваются через env (`PROTOCOL_POOL_RPS`,
  `PROTOCOL_POOL_SPREAD_N`) — код ступеней не нужен.
- `rpc_protocol_pool._PROVIDER_DEFS`: голова (первые 4 = вся круговая раскладка) —
  **publicnode → Chainstack → dRPC-key → blastapi**, все 15/15 на `--heavy` (11:00 UTC);
  хвост — Infura, Tenderly, GetBlock, base.org, dRPC, Zan. Мёртвые R3 из списка убраны.
- П. 3: пул начинается с publicnode, attack — с Chainstack. Но раскладка всё равно
  по четырём, поэтому оба пути **делят** Chainstack и publicnode.
- Тест `tests/test_rpc_r5_protocol_head_2026_09_27.py` (4). Весь набор **852 passed**.

⚠️ **До ступеней RPS — проверить квоты ключевых узлов** (в кабинетах; замером не видно).
На **Chainstack** теперь сходится всё: attack-проход раз в 8 с (R1), preconf-фолбэк фида
(R2), первый WSS (R4), голова confirm-цепочки и ¼ протокольного пула (R5). При RPS=8 это
~2 req/s только от пула ≈ 170k/сутки. Если у плана Chainstack месячный лимит запросов —
на ступени 8 можно выжечь его за дни, и тогда откажут сразу attack, фолбэк preconf и WS.
То же для dRPC-key (CU). Правило приёмки: на каждой ступени смотреть `off[Chainstack:…]`
и `[MORPHO_ATTACK] … failed`, а не только `cycle≈`. Если квота мала — `PROTOCOL_POOL_SPREAD_N`
оставить 4, но Chainstack из головы пула убрать (заменить на Infura или Tenderly).

publicnode под 4 Гц отдаёт 429 и расходящиеся реплики (soak R2) — здесь он на ≤2 req/s при
RPS=8. На ступенях следить за `off[publicnode:…]`: если растёт — убрать его из головы первым.

Состояние «до» (из проверки R1, 10 мин до 10:53 UTC): `[MORPHO_REFRESH] rpc=171 in 50s,
throttle_wait=45.9s, cycle≈43.5m`.

### R6 · SVR-планировщик: снять 4 req/s с base.org 🟡 P1

1. `svr_apply_scheduler._urls` — publicnode первым (getLogs ✅), base.org в хвост.
2. Ротация по 429 уже есть — добавить её и для bootstrap (сейчас 7× `bootstrap failed: 429` на старте).
3. `price_worker._onchain_ratio_worker` (`RPC_NATIVE` без ротации) — перевести на `get_spot_w3()`.

Приёмка: 0 `bootstrap failed` на старте; `ONCHAIN_RATIO_FAIL … 429` — 0; `[SVR_SCHED] stats`
`morpho_wakes` не падает относительно `scheduled`.

(applied-путь через AaveOracle — отдельная задача, см. 1.5.)

**Сделано 27.09 (код, не задеплоено):**
- `svr_apply_scheduler._svr_http_urls()` = **blastapi → publicnode → Tenderly → base.org**
  (RPC_WARM = Tenderly — дубль убран, Lava пуст). 🆕 Отступление от плана («publicnode
  первым»): publicnode под частым опросом — 429 и `range beyond head` (soak R2; под одним
  SVR-темпом 2 Гц — 3 таких за 5 мин). blastapi под лупом 4 Гц **и** SVR 2 Гц одновременно
  5 мин — 3194/3194. Окно скана здесь ≤9 блоков (после ошибки — `head-8`), потолок blastapi — 10.
- 🆕 newHeads-тред (`getAssetPrice` раз в 0.15 с **ровно в окне apply**) был прибит к
  `RPC_NATIVE` отдельно от основного списка — теперь голова того же порядка.
- Возврат к голове раз в 60 с; ротация и на 400/401/402/403/413/5xx (было только 429/timeout —
  на 400 от blastapi при окне >10 блоков цикл остался бы на месте).
- Bootstrap: после первого 429 RPC до конца попытки не дёргается (конфиг-проверки `hard_skip`
  идут дальше — это поймал тест 01.09), вызывающий ротирует URL и дочитывает остальное.
- `price_worker._onchain_ratio_worker`: `RPC_NATIVE` → `get_spot_w3()`; транспортный отказ
  → `get_spot_w3(rotate=True)` + пересборка контрактов. Ревёрт (`BadFunctionCallOutput`, rETH —
  похоже, неверный адрес) не ротирует.
- Тесты `tests/test_rpc_r6_svr_off_base_org_2026_09_27.py` (6). Весь набор **858 passed**.

Приёмка — как в плане, плюс `[SVR_SCHED] rotate →` — единичные, с `возврат к голове` следом.

### R7 · Гигиена и документация 🟢 P2

1. Маскировать ключ в URL во всех логах: один хелпер `host_of(url)` и использовать его в
   `[ORACLE_AIO]`, `[RPC_*_POOL]`, `[FLASHBLOCKS]` и т.д.
2. `RPC_MAP_BASE.md` — переписать §0 (справочник слой → RPC) по итогам R1–R6, историю 11–12.08
   оставить ниже под заголовком «история».
3. Heartbeat: одна строка `[RPC] alive=N/M quarantined=K` + топ-3 по ошибкам за окно для всех пулов,
   а не только протокольного.
4. `rpc_probe_prod.py` — прогонять раз в неделю вручную; при смене провайдеров обновлять §1.1.

**Сделано 27.09 (код, не задеплоено):**
- Состояние «до» — journald прода за 48 ч, поиск ключевых хостов с путём: утекали
  `[ORACLE_AIO]` ×11 (rotating / block_number error: Ankr, BlockPI, Thirdweb-key, AllThatNode,
  Alchemy WSS), `[PRICE]` ×3 и `[ORACLE_AIO] price_feed_loop` (`Could not connect to: wss://…alchemy…/<ключ>`),
  `[UNI_WS]` ×3 (Chainstack WSS), `[SVR_SCHED] newHeads WS armed` ×3 (**Zan** — `url[:45]` хватал ключ),
  `[ORACLE_TX]` ×2 (`requests`: `for url: https://…allthatnode…/<ключ>`).
- `services/url_mask.py`: `host_of(url)` и `mask_urls(text)` (http/https/ws/wss, aiohttp `url=URL('…')`,
  `requests … for url:`, web3 `Could not connect to:`). Копии из R2 (`sniper_oracle._mask_urls`,
  `flashblocks_feed._mask`) переведены на него. Применено: WS-ошибки `[ORACLE_AIO] price_feed_loop`,
  `[PRICE]`, `[MORPHO_WS]`, `[FLASHBLOCKS_WS]`; `[ORACLE_TX]`/`[PROTO_STATE] blockNumber error`;
  `[SVR_SCHED] newHeads WS armed/failed`; `[PRICE] ⛔️ HTTP … от` и `ONCHAIN_RATIO_FAIL`;
  `[POSITIONS] warm pool … cooldown`; ошибки cold/logs/protocol-пулов.
- `services/rpc_health.py` → строка сразу за `[MORPHO_REFRESH]`:
  `[RPC] 300s: cold 10/10 · logs 6/6 · protocol 10/10 · oracle_logs 6/6 | quarantined=14 | top_err: …`
  — живые/всего по каждому пулу, число выключенных карантином переменных, топ-3 прироста ошибок
  **за окно** (а не с рестарта). Для oracle-лупа — новый счётчик отказов по URL.
- `docs/RPC_MAP_BASE.md` переписан: §0 — роль → порядок **снятый из кода** (импорт модулей после
  карантина), §0.1 — живость провайдеров, §0.2 — открытые вопросы, §0.3 — регламент
  (`rpc_probe_prod.py` раз в неделю; для постоянного опроса — soak на каденции). Разделы 11–14.08 —
  ниже под «История».
- 🆕 Найдено при съёмке карты, не правили (в §0.2 карты): `rpc_logs_pool` начинается с
  Tenderly → base.org, `rpc_cold_pool` — с base.org; confirm-цепочка — как в R2.
- Тесты `tests/test_rpc_r7_hygiene_2026_09_27.py` (10): маска на пяти форматах ошибок, `host_of`,
  окно ошибок в `[RPC]`, все пулы в строке, счётчик лупа, ни одного `print(…url[:N]…)` в
  `workers/`/`services/`. Весь набор **868 passed**.

Приёмка: `journalctl … | grep -E "chainstack\.com/|drpc\.live/|infura\.io/v3/|getblock\.io/|zan\.top/"` → 0;
строка `[RPC]` раз в heartbeat; `quarantined=14` (с Alchemy).

---

### R8 · Хвост R7: `oracle_tx_worker` и cold/logs-пулы 🔴 P0 (добавлена 27.09)

Найдено при съёмке карты в R7 и разобрано перед деплоем по решению пользователя.

Что было:
- 🔴 **`oracle_tx_worker` — второй 4-Гц поллер `AnswerUpdated`** (`blockNumber` каждые
  `ORACLE_TX_SCAN_SEC`=0.25 с + `getLogs` на новый блок, ≈4.5 req/s), в режиме «только Morpho»
  он запущен. Брал `w3` из **общего `rpc_logs_pool`**: голова Tenderly (soak 4 Гц — 429 на 18-й с),
  после 429 — выбор по score, где base.org (36 мс, лимит общий с mainnet-preconf) выигрывает.
  То есть R2 снял с base.org один 4-Гц луп, а второй такой же оставался. `getLogs error` печатал
  URL с ключом (R7 его пропустил).
- `rpc_logs_pool`: Tenderly → AllThatNode → Lava → base.org → dRPC → …;
  `rpc_cold_pool`: **base.org [1]**, поиск всегда с индекса 0 — весь трафик пула в base.org.
  В режиме Morpho живы из их клиентов: `oracle_tx` (logs), `morpho_discovery` (logs, раз в 30 с),
  `dex_liquidity` (cold, раз в 60 с); 24 Aave-воркера не стартуют.

Замер с прода перед решением (10 мин, одновременно, стоп после 10 ошибок):

| нагрузка | узел | ok / вызовов | ошибки |
|---|---|---|---|
| oracle-луп 4 Гц (full) | blastapi | 4165/4166 | 429 ×1 |
| SVR 2 Гц (full) | blastapi | 2225/2225 | — |
| oracle_tx 4 Гц (bn + getLogs на новый блок) | blastapi | 2506/2506 | — |
| **итого на blastapi ≈15 req/s** | | **8896/8897** | |
| oracle_tx 4 Гц отдельно | publicnode | 2534/2539 | `-32602 range beyond head` ×5 |

Код:
1. `oracle_tx_worker` — свой клиент на **порядке `_ORACLE_LOGS_URL_POOL` и общей таблице кулдаунов**
   oracle-лупа (`_logs_url_cool_until`, `_logs_cooldown_for`, `_next/_preferred_logs_idx`,
   счётчик для `[RPC]`): 429 у одного — уходят оба; возврат к голове раз в 60 с; строка
   `[ORACLE_TX] rotate → [i] <хост> (…; <хост> cooldown Ns)`. Темп (`_acquire_slot`, 0.25 с) не менялся.
   `getLogs error` — через `mask_urls`.
2. `rpc_logs_pool` = publicnode → Tenderly → Infura → GetBlock → Zan (по потолку окна; base.org,
   dRPC, мёртвые — убраны). Остались только редкие вызовы с широкими окнами.
3. `rpc_cold_pool` = publicnode → blastapi → Tenderly → dRPC-key → Chainstack → dRPC → GetBlock →
   Infura → Zan → **base.org последним**.
4. Re-confirm watchdog `ws_lead` (`_wsl_candidates`): base.org — в хвост.
5. Тесты `tests/test_rpc_r8_cold_logs_oracle_tx_2026_09_27.py` (5; по исходнику — поведение
   ротации то же, что у лупа, покрыто тестами R2). Весь набор **873 passed**. `RPC_MAP_BASE.md` §0/§0.2 обновлены.

Приёмка: `[ORACLE_TX] rotate` — единичные, с «возврат к голове» следом; в `[RPC]` у `oracle_logs`
нет роста `top_err` у blastapi; `[FLASHBLOCKS] poll error` — фон (метрика R2 теперь
включает и этот вклад); в journald нет `[RPC_LOGS_POOL] base.org` / `[RPC_COLD_POOL] base.org`.

Откат: вернуть списки пулов и `get_logs_w3`-клиент в `oracle_tx_worker` (один файл).

---

## 2.1 Деплой R1–R8 — 2026-09-27 12:26:37 UTC (код `8da58fbd`)

rsync по `VIRGINIA.md` (сухой прогон — 35 файлов, без удалений), `import main` на хосте (py3.12)
до рестарта, `systemctl restart le-base`. Старт: `quarantined 13` (на проде `RPC_FLASHBLOCKS_PRECONF_WS`
и так пуст), `oracle_logs_loop … aggregator map → 7 feeds (shared)` сразу, `price_feed_loop: WS
subscribed via chainstack` без паузы на Alchemy, `[MORPHO_WS] … via chainstack`, preconf-фид
`mainnet-preconf → chainstack → blastapi`, SVR `armed: 7 Dual feeds`.

**Приёмка после прогрева, окно 12:37–12:47 UTC (10 мин) против 12:16–12:26 до деплоя:**

| метрика | до | после |
|---|---|---|
| `[FLASHBLOCKS] poll error` | 79 | **0** |
| `preconf_ep` mainnet-preconf err | растёт (849 за 2 ч 12 мин) | **1223/0** |
| `[MORPHO_ATTACK]` failed | 100% (75/75 по пулу) | **0%**, published 76 / 5 мин |
| `[RPC_PROTOCOL_POOL] base.org error` | 75 | **0** |
| упоминаний `mainnet.base.org` в логе | — | **0** |
| ключи в журнале / Traceback | 5 тегов | **0 / 0** |
| SVR `bootstrap … failed` на старте | 7 | **0** |
| `oracle_logs_loop → rotating` | — | 0 |
| `adm_queue` | lag 3 070 с, cycle 44–83 мин | lag 1 с, cycle≈0.0 (⚠️ первые 20 мин после рестарта — судить после 2 ч) |

Наблюдения:
- blastapi за 10 мин 4× отдал 429 и `[ORACLE_TX]`, и `[SVR_SCHED]` (одновременно — общий лимит),
  каждый раз ротация (Chainstack / publicnode) и `возврат к голове` через минуту. soak 10 мин
  дал 1× 429 при ~15 req/s — на проде к ним добавляется фон. Следить за частотой; рычаг, если
  вырастет, — каденция `ORACLE_TX_SCAN_SEC` (два 4-Гц поллера одного и того же).
- ⚠️ Мой дефект R7: строка `[RPC]` стояла вне heartbeat-ветки — 108 строк за 10 мин. Исправлено
  в коде (отступ + `rpc_health.maybe_summary` не чаще 30 с + тест), **не задеплоено** — ехать со
  следующим рестартом (шум, не поведение).
- `[PRICE] cbETH/LBTC/EURC/syrupUSDC aggregator resolve failed (mainnet.base.org): 429` на старте —
  у этих адаптеров нет `aggregator()` (Tenderly ревертит, base.org — 429), разово ~8 вызовов. Не RPC-проблема.
- 🔴 **Отдельная задача (не RPC):** `ONCHAIN_RATIO_FAIL weETH/wstETH/rETH #80` — 80 из 80 опросов
  `BadFunctionCallOutput`. `eth_getCode` по всем трём адресам `price_worker._RATIO_CONTRACTS` на Base —
  **0 байт** (адреса не из этой сети). До R6 у weETH/wstETH это маскировал 429 от base.org.
  On-chain ratio-guard на Base не работал никогда.

### 2.2 После деплоя, 27.09 ~12:56–13:00 UTC

- Редеплой `bc64d2ff` в 12:52:02 (строка `[RPC]` — раз в heartbeat): проверено, 5 строк за 3.5 мин,
  `[FLASHBLOCKS] poll error` 0, Traceback 0.
- **R4 шаг 2 сделан** (по «да» пользователя): из `.env`, `.env.live`, `.env.dryrun` на хосте удалён блок
  Alchemy (`RPC_RECEIPT`, `WS_ORACLE`, `RPC_FLASHBLOCKS_PRECONF_WS` + комментарий), бэкапы
  `.env.bak.20260927_125631_*_pre_alchemy_removal` (600; rsync-exclude `.env.*` их не трогает).
  Рестарт не нужен — значения и так гасил карантин; со следующего старта `quarantined 11`.
  Ключ Alchemy остаётся в бэкапах и в git (`scripts/results_rpc_stress_test/*.txt`) — **отозвать в кабинете**.
- 🔴 **Квота Chainstack** (console, 27.09 ~12:58 UTC): план **Developer — 3 000 000 RU/мес**, период
  12.09–12.10, использовано **1 303 938 (44%)**, **Extra usage выключен** (при исчерпании — отказы).
  Осталось ~1.70M на 14 дней ≈ **121k RU/сутки ≈ 1.4 req/s**. По дням: 18–22.09 — 14–47k,
  23.09 — 178k, 24.09 — 483k (S19-сплит), 25.09 — 147k, 26.09 — 31k, 27.09 к 13:00 — 104k.
  Statistics обновляется раз в несколько часов — расход после деплоя там будет видно не раньше вечера.
  Оценка после R1–R8: протокольный пул 3.3 req/s × ¼ ≈ 0.8 req/s ≈ **72k/сут** + attack (38 проходов /
  5 мин × 1+N вызовов) ≈ 20–60k/сут + редкие (sentinel, confirm, фолбэки, WS) ⇒ **≈95–140k/сут —
  на грани бюджета**, ступени `PROTOCOL_POOL_RPS` 5→8 невозможны без выхода за квоту.

### 2.3 Chainstack в голове протокольного пула — замена не найдена (27.09 13:19–13:29 UTC)

Решение пользователя было «убрать Chainstack из головы пула»; перед правкой — замер кандидатов
**приростом к живой нагрузке прода** (тяжёлый `aggregate3` по 343 рынкам, 10 мин, стоп после 10 ошибок):

| кандидат | темп | ok / вызовов | p50 / p95 | ошибки |
|---|---|---|---|---|
| Tenderly (4-м в раскладку) | 0.85 req/s с нуля | 461/471 | 246 / 263 мс | **429 ×10 → стоп на 553 с** |
| publicnode (раскладка на 3) | +0.3 req/s | 180/180 | 57 / 321 мс | — |
| dRPC-key (раскладка на 3) | +0.3 req/s | 180/180 | 83 / 193 мс | — |
| blastapi (раскладка на 3) | +0.3 req/s | 174/180 | 56 / 100 мс | **429 ×6** |

На проде за те же 10 мин: 11 ротаций горячих путей (`[ORACLE_TX]`/`[SVR_SCHED]`/луп) против ~8 обычно —
**blastapi уже на пределе** (луп 4 Гц + SVR + oracle_tx). В живом пуле `off[dRPC-key:31/44,blastapi:5/60]`:
dRPC-key уже отдаёт 429 на всплесках (пул шлёт вызовы параллельными пачками, замер — по одному),
серии «подряд 30–31». Infura — нельзя (ключ общий с v3 Ohio, дневной лимит кредитов меньше расхода пула).

**Вывод:** свободной замены нет. Убрать Chainstack = переложить ~0.8 req/s тяжёлых вызовов на dRPC-key
(429 на всплесках) и blastapi (голова горячего oracle-лупа) — риск для горячего пути дороже экономии квоты.
**Код не менялся; пул остаётся publicnode → Chainstack → dRPC-key → blastapi.**

**Как мерить расход Chainstack** (console → Billing → Usage → Usage details, RU по дням; Statistics
обновляется раз в несколько часов):
- 27.09: 103 734 RU к ~13:00 UTC (почти всё — до деплоя 12:26). Итог дня минус 103 734 ≈ расход
  за ~11 ч после деплоя.
- **28.09 — первые полные сутки после деплоя** → сравнить с бюджетом **≈121k RU/сутки**
  (1.70M осталось на 14 дней до сброса 12.10; Extra usage выключен).

**Если факт > ~110k/сутки — варианты по возрастанию цены:**
1. Весовая раскладка в `rpc_protocol_pool.get_protocol_w3`: Chainstack получает реже остальных
   (например, 1 из 6 вызовов вместо 1 из 4), не выпадая из пула. Правка кода + деплой.
2. Замерить, сколько RU реально ест attack-путь (Chainstack первый у `morpho_attack`, 38 проходов /
   5 мин × 1+N вызовов), при необходимости — каденция near-liq 8 с → 12 с.
3. Включить Extra usage (pay-as-you-go) в Chainstack как страховку от отказа — решение пользователя (деньги).

Ступени `PROTOCOL_POOL_RPS` 3 → 5 → 8 (R5) **заблокированы**: у пула нет свободного запаса ни на
Chainstack (квота), ни на blastapi/dRPC-key (429). Сначала — добавить ёмкость (платный/ещё один
бесключевой узел) или снизить нагрузку.

> 🆕 **27.09, после §2.3:** ключ Infura больше **не общий с v3** — пользователь выдал отдельный
> (`2a575e…`, другой аккаунт), `.env`/`.env.live`/`.env.dryrun` на хосте обновлены (бэкапы
> `*.bak.<время>_pre_infura_key`), без рестарта. Довод «Infura — нельзя» из §2.3 снят; перемерить
> Infura кандидатом в протокольный пул после следующего рестарта. Подробно — v3 `2026-09-27_RPC_REVISION_V3.md` §1b.6.
> **Рестарт le-base 27.09 16:34:13 UTC** (по просьбе пользователя, ради нового ключа Infura). Код не менялся —
> сухой rsync: только этот документ. Старт: `quarantined 11`, пулы cold 10/10 · logs 5/5 · protocol 10/10 ·
> oracle_logs 6/6, Infura — cold [8] / logs [3] / protocol [5], Traceback 0, ключ в журнале 0; протокольный пул
> сразу отдал Infura фолбэк после двух 429 от blastapi. ⚠️ Окно steady state для §4a п.2 теперь с 16:34.

## 4a. На следующую сессию (28.09)

1. Chainstack console: RU за 27.09 (итог) и 28.09 → решение по §2.3 (вариант 1/2/3 или ничего).
2. Steady state ≥2 ч после деплоя (журнал с 12:52:02 UTC): `adm_queue lag/cycle≈` в `[MORPHO_REFRESH]`
   (первые 20 мин: lag 1 с, cycle≈0 — подтвердить или опровергнуть на длинном окне),
   `[MORPHO_ATTACK] failed/sweeps`, `[FLASHBLOCKS] poll error`, `preconf_ep`.
3. Частота 429 у blastapi: `[ORACLE_TX] rotate` / `[SVR_SCHED] rotate` / `rotating` за сутки
   (27.09: ~8 / 10 мин с возвратом к голове). Если растёт — рычаг: каденция `ORACLE_TX_SCAN_SEC`
   (два 4-Гц поллера одного `AnswerUpdated`: oracle_logs_loop + oracle_tx_worker).
4. `rpc_probe_prod.py` через 24 ч после деплоя (приёмка R2/R3): AllThatNode — ожил ли после снятия
   нашего лупа (тогда вернуть из карантина); blastapi/publicnode/Tenderly без 429 в probe.
5. Открыто: confirm-цепочка `morpho_gate` — preconf-звенья на base.org и publicnode, проверка
   семантики `eth_call@pending` (RPC_MAP_BASE §0.2).
6. Отдельная задача (не RPC): `price_worker._RATIO_CONTRACTS` — 0 байт кода на Base по всем 3 адресам
   (weETH/wstETH/rETH), ratio-guard не работал никогда (§2.1).
7. За пользователем: отозвать ключ Alchemy в кабинете (остался в бэкапах `.env.bak.*` и в git).

## 3. Не делаем в этом плане
- ❌ Платные RPC, включая Alchemy, и `RPC_FLASHBLOCKS_PRECONF_WS`.
- ❌ Логику applied-пути SVR через AaveOracle (1.5) — отдельная задача.
- ❌ Пороги гейта и экономику (`MORPHO_MIN_*`) — режим верификации не трогаем.

## 4. Журнал

| дата UTC | сессия | коммит | что | приёмка до |
|---|---|---|---|---|
| 2026-09-27 | R0 | — | ревизия, этот документ, `scripts/rpc_probe_prod.py` | — |
| 2026-09-27 | R1 | `0cadad2f` | attack-кандидаты Chainstack→publicnode→dRPC-key→GetBlock, снята атрибуция attack→пул, счётчики + heartbeat `[MORPHO_ATTACK]` | 100% failed (75/75 за 10 мин) |
| 2026-09-27 | R1 | (этот коммит) | проверка перед деплоем: тесты, `.env`-кандидаты, `--heavy` с прода (GetBlock 402), состояние «до», dry-run rsync; решение — общий деплой после R7 | 75/75 за 10 мин |
| 2026-09-27 | R2 | `5669625d` | oracle-пул без base.org и мёртвых, кулдаун по классу отказа, возврат к голове, карта агрегаторов на старте, sentinel с base.org, preconf-фид → Chainstack/blastapi, маскировка ключей | `poll error` 58–61/10 мин; publicnode-фолбэк 0/237 |
| 2026-09-27 | R3 | `db45ecbe` | `_DEAD_RPC_HOSTS` (10 хостов), строка `[CONFIG] quarantined` без ключей, env-списки фильтруются | 10 провайдеров 0/10 в пулах |
| 2026-09-27 | R4 | `f1bd2623` | шаг 1: Alchemy в карантине, гейты WS по пулу, RBF по receipt-цепочке | 25 с без WS-цен на каждом старте |
| 2026-09-27 | R5 | `7bd9b73e` | голова протокольного пула по `--heavy`; ступени RPS — через env после деплоя | `cycle≈43.5m`, `throttle_wait=45.9s` |
| 2026-09-27 | R6 | `e271ba0d` | SVR → blastapi-голова, bootstrap без серии 429, ratio-воркер на spot-ротации | 7× `bootstrap failed: 429` на старте |
| 2026-09-27 | R2 | (этот коммит) | поправка по soak 4 Гц: голова лупа blastapi (publicnode — 429 на 170 с), sentinel → Chainstack; first-seen: pending первым | — |
| 2026-09-27 | R7 | (этот коммит) | `services/url_mask` + маскировка во всех найденных логах, строка `[RPC]` (`services/rpc_health`), `RPC_MAP_BASE.md` §0 из кода + регламент | ключи в 5 тегах journald за 48 ч |
| 2026-09-27 | R8 | (этот коммит) | `oracle_tx_worker` на порядке и кулдаунах oracle-лупа, logs-пул без base.org, cold-пул base.org в хвост; soak blastapi ≈15 req/s 10 мин — 8896/8897 | 2-й 4-Гц поллер на Tenderly → base.org |
