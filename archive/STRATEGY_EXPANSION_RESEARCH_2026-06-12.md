# Исследование стратегий расширения — 2026-06-12

> **Цель:** карта всех кандидатов на следующую стратегию после Aave-Arbitrum v3, классифицированных по edge, сложности реализации, переиспользованию кода v3 и требуемому капиталу. Плюс архитектурный вердикт: что делать в рамках движка, что отдельным процессом, что отдельным проектом.
> **Метод:** код v3 (`main.py`, `config.py`, `AAVE_PIPELINE_FULL_SCHEMA.md`), опыт v2 (аудиты #21–#82, особенно #74/#76/#77), веб-ресёрч июнь 2026.
> **Ограничение от оператора:** капитальные стратегии в работу пока НЕ берём — они в таблице со «входным билетом» для будущего решения.

---

## 1. Что у нас уже есть (активы для переиспользования)

### 1.1 Движок v3 — разбор по слоям переносимости

| Слой | Компоненты | Переносимость |
|---|---|---|
| **Chain-agnostic ядро** | watchlist/position cache, gate chain skeleton, kill switch, TG-бот, DB-слой, receipt_collector, worker supervisor, profit_simulator (частично) | ✅ Переносится на любой EVM-чейн/протокол |
| **Oracle-стек** | price_worker (Chainlink WSS), oracle_tx_worker (250ms getLogs), monotonic round guard, SVR-apply детекция, CEX price worker, LST composite | ✅ Любой чейн с Chainlink; ⚠ частично — для Pyth/RedStone-чейнов нужна замена источника |
| **Arbitrum-специфика** | sequencer_feed (binary l2Msg decode), Kairos/Gattaca EL, arb1-endpoints, RPC-карта, 2ms RTT Ohio | ❌ Не переносится. На другом чейне — свой эквивалент (Base: flashblocks stream) |
| **Aave-специфика** | HF-математика, liq_price формула, breakdown, calldata encoder, E-Mode/LT логика | ✅ На Aave v3 другого чейна — почти 1:1; ⚠ на другой протокол — только паттерн |
| **Контракты** | FlashLiquidator v19 (Aave, Balancer batch OP=15) | Чейн-специфичен, но шаблон отработан |

### 1.2 Спящие активы (уже оплачено, не используется)

- **FlashLiquidatorProtocol v1 задеплоен** (`0xc0f5EB89DAd55c7560424bDEc1Ed335423F4FFaE`): Compound OP=6/13, Euler OP=7, Morpho OP=8, Dolomite OP=9 (stub), Silo OP=10 (stub). 5 операторов. **Python-обвязка не сделана** — это самый дешёвый незавершённый актив.
- **v2 адаптеры**: `compound_adapter.py` (927 строк, все фиксы аудитов #49/#77), euler-адаптер + EVC-логика, protocol_manager, bootstrap-скрипты (compound_bootstrap, euler_bootstrap). База: ~1500+ Compound и ~150–400 Euler заёмщиков уже в DB v2.
- **v2 арбитражный опыт**: аудиты #21/#22/#71/#72/#76 — break-even математика, известные структурные ловушки (oracle freshness gate, stale DEX price, триггер не от того источника).

### 1.3 Уроки v2 (почему «много стратегий» не взлетело)

1. **Арбитражные стратегии имели микро-edge** ($5–30/событие) и требовали той же latency-дисциплины, что ликвидации, но писались как «побочные» — без freshness-гейтов → фантомные спреды, реверты.
2. **Nonce-коллизии между стратегиями** (аудит #77 P0): параллельные исполнители без общего `allocate_nonce()`. В v3 это решено централизованно — любая новая стратегия обязана идти через общий nonce-менеджер.
3. **Каждая включённая стратегия грузила cold pool и CPU** (t3.medium задыхался). Сейчас c6i.large (2 vCPU) — headroom ограничен, это реальный лимит на «всё в одном процессе».
4. **Распыление внимания**: 10+ полуработающих стратегий хуже одной добитой. v3 доказал обратный подход.

---

## 2. ГЛАВНАЯ ТАБЛИЦА СТРАТЕГИЙ

Шкалы: **Edge** = ожидаемая прибыль × (1 − конкуренция), ★1–5. **Сложность** = недели solo-разработки с Claude. **Reuse v3** = доля переиспользуемого кода/инфры. **Капитал** = свой капитал сверх газа (0 = flash-loan-able).

### Группа A — Ликвидации, другие протоколы на Arbitrum (тот же сервер, тот же oracle-стек)

| # | Стратегия | Edge | Объём ниши | Сложность | Reuse v3 | Капитал | Как интегрировать | Приоритет |
|---|---|---|---|---|---|---|---|---|
| A1 | **Compound v3 Arbitrum** (cUSDCv3/cWETHv3) | ★★☆☆☆ | Мал.: рынки Arbitrum невелики, средн. ликвидация $0.1–5k, редкие | **1–2 нед** (контракт готов, адаптер v2 портировать) | ~70% | 0 | **В v3**: отдельный cold-scanner + общий sniper/nonce/broadcast | **P1 — дешёвый добив** |
| A2 | **Euler v2 Arbitrum** (EVC, reverse Dutch) | ★★★☆☆ (конкуренция ~0 по аудиту #74, но рынок сжался: −48% за DRIP, ~$26M) | Мал./средн., зато эксклюзив | 2–3 нед (Dutch-auction timing — нужен «выжидающий» fire-режим) | ~65% | 0 | **В v3**: свой HF-эквивалент (unit-of-account), общий fire-путь | **P1–P2** |
| A3 | **Morpho Blue Arbitrum** | ★★☆☆☆ (официальный open-source бот → конкуренция коммодитизирована) | Мал. на Arbitrum (объёмы Morpho — Ethereum/Base) | 2–3 нед | ~65% | 0 | В v3 | P3 |
| A4 | **Fluid Arbitrum** | ★☆☆☆☆ (liquidation penalty ~0.1%, поглощается обычными свопами через их DEX — внешнему ликвидатору почти нечего брать) | $227M market size Arb, но маржа структурно убита | 3–4 нед | ~60% | 0 | — | **Skip** (мониторить) |
| A5 | **Dolomite / Silo Arbitrum** | ★☆☆☆☆ (Dolomite −60% за DRIP; Silo растёт, но осн. объём на Sonic) | Очень мал. | 2–3 нед каждый (stubs OP=9/10 в контракте) | ~60% | 0 | — | Skip |
| A6 | **Governance-triggered волны** (LT-снижения/freeze в Aave/Compound DAO → предсказуемая когорта ликвидаций, кейс rsETH LT=0.1%) | ★★★☆☆ (время известно заранее — edge planning, не latency) | Эпизодически, $1–50k/событие | **0.5–1 нед** (монитор governance-форумов/queued proposals + предрасчёт когорты) | ~90% | 0 | **В v3**: cold-воркер + TG-алерт | **P1 — почти бесплатно** |

### Группа B — Другие чейны (отдельный деплой; latency-инфра не переносится)

| # | Стратегия | Edge | Объём ниши | Сложность | Reuse v3 | Капитал | Как интегрировать | Приоритет |
|---|---|---|---|---|---|---|---|---|
| B1 | **Aave v3 Base** (+ потом Moonwell/Morpho-Base на той же инфре) | ★★★☆☆ (объёмы реальные; конкуренция есть, но игра знакомая: flashblocks = 200ms latency-аукцион, priority fee почти не решает — решает позиция во flashblock, т.е. **latency, наш профиль**) | Base — топ-чейн по числу ликвидаций (не-ETH чейны = 80% всех событий Aave, средняя $4–7k) | **4–8 нед** (порт RPC-карты, flashblocks stream вместо sequencer feed, выкинуть Timeboost, новый сервер у Base-секвенсера, контракт-деплой) | **~80% кодовой базы** (протокол тот же — HF/breakdown/liq_price 1:1) | 0 (+$70–140/мес второй сервер) | **Отдельный процесс/сервер, тот же репозиторий** (chain-config параметризация) | **P0 стратегический — главный кандидат на «следующий большой шаг»** |
| B2 | **Aave v3 MegaETH** ($667M supply — уже больше Arbitrum!) | ★★★★☆? (чейн запущен недавно, ботэкосистема незрелая — окно первопроходца; риск: real-time чейн 10ms, native-аукционы типа Avon могут закрыть нишу) | Средн./раст. | 6–10 нед (всё новое: feed, ordering, RPC; высокая неопределённость) | ~70% | 0 | Отдельный процесс/сервер | **P2 — research-spike 2–3 дня, потом решать** |
| B3 | **Aave v3 Plasma** ($521M supply, стейбл-чейн) | ★★☆☆☆? (коллатерал в осн. стейблы/USDT — ликвидаций структурно мало; utilization аномальная 186%) | Неясен | 4–6 нед | ~75% | 0 | Отдельный процесс | P3 — research-spike |
| B4 | **HyperEVM** (HyperLend ~$540M, Felix CDP) | ★★★☆☆ (молодая экосистема, но ликвидации частично протоколизированы через CLOB-precompiles — внешним ботам остаётся остаток) | Средн. | 6–10 нед (CLOB-precompiles, новые контракты, новый феномен) | ~50% | 0 | Отдельный процесс/проект | P3 |
| B5 | **Aave v3 Ethereum mainnet** | ★☆☆☆☆ для нашей модели (75% долларового объёма ликвидаций Aave — здесь, НО: Chainlink SVR уже перехватывает 73–90% OEV в пользу протокола, остальное — война бандлов Flashbots; latency-edge не работает, решает bid) | Огромный, но «огорожен» | 6+ нед и это другая игра (см. C4/D) | ~60% | bid-капитал | — | Skip в текущей модели |

### Группа C — MEV-смежные стратегии (на существующей Arbitrum-инфре)

| # | Стратегия | Edge | Объём ниши | Сложность | Reuse v3 | Капитал | Как интегрировать | Приоритет |
|---|---|---|---|---|---|---|---|---|
| C1 | **Oracle-DEX gap arb v2-реинкарнация** (WETH AnswerUpdated → ARB/WBTC/LINK lag на DEX; окно 50–200ms) | ★★★☆☆ (математика v2: $5–20/событие при 0.5% deviation, Balancer 0% FL снижает break-even до 0.20%; v3-стек закрывает все три структурные дыры аудита #76: oracle freshness — есть, round confirm — есть, SVR-apply — есть) | $300–1500/мес оценочно | **2–3 нед** (детектор поверх готового oracle-стека; контракту нужен arb-OP — v19 их вырезал, можно дёшево вернуть в v20 или юзать Protocol-контракт) | ~85% | 0 | **В v3** (отдельный воркер + общий broadcast/nonce) | **P2** |
| C2 | **Cross-DEX arb LST** (Camelot↔Uniswap wstETH/weETH) | ★★☆☆☆ (жизнеспособно 2/5 пар, $8–30/событие, события редкие) | $100–500/мес | 1–2 нед (поверх C1-инфры) | ~85% | 0 | В v3, вместе с C1 | P3 |
| C3 | **Atomic backrun** (ликвидация+арб одним TX — fusion calldata из v2) | ★★☆☆☆ (добавка +5–15% к профиту крупных ликвидаций, не самостоятельная стратегия) | Прирост к существующему | 1–2 нед (порт opportunity_fusion в v3) | ~90% | 0 | В v3 (расширение decision/breakdown) | P2–P3 |
| C4 | **OEV-аукционы как searcher** (Pyth Express Relay; SVR-searcher на mainnet) | ★★★☆☆ (другая игра: побеждает bid, не latency → предсказуемо, без RTT-войны; маржа срезана отчислением протоколу 65–80%; участники — Wintermute, Flow Traders и пр.) | Растущий (SVR: $675M ликвидаций / $16M recapture за 9 мес) | 2–4 нед на первый интегрированный протокол | ~50% (детекция позиций переносится, исполнение — новое) | газ-флоут ~1–2 ETH (bid из выручки) | Отдельный модуль, можно в репо | **P2 — стратегический хедж** (если OEV-модель съест классические ликвидации, мы уже внутри) |
| C5 | **Morpho pre-liquidations** (заёмщики сами задают ранний триггер и бонус) | ★★☆☆☆ (ниже конкуренция, чем обычные ликвидации Morpho, но мало позиций с opt-in) | Мал. | +0.5 нед к A3 | — | 0 | Вместе с A3 | P3 |

### Группа D — Капитальные стратегии (НЕ СЕЙЧАС; «входной билет» для будущего)

| # | Стратегия | Edge | Капитал (минимум → комфорт) | Почему в списке |
|---|---|---|---|---|
| D1 | **CEX-DEX arb** (Binance↔Arbitrum/Base) | ★★★★☆ — но это игра Selini/Wintermute (3 searcher'а держат 75% объёма; 94% timeboosted-TX — именно это) | **$100k → $500k+** инвентаря на обеих сторонах + наш RTT 2ms уже есть | Самый большой стабильный MEV-пул; наша инфра (sequencer feed, EL) — половина входного билета |
| D2 | **Timeboost EL self-bidding** (свои раунды вместо Kairos pay-per-success) | ★★★☆☆ (Kairos сейчас выигрывает 75–80% раундов; селф-бид имеет смысл только при стабильном потоке наших TX, иначе сжигание) | Депозит + **5–20 ETH флоут**; burn-риск $50–500/день | Если объём наших ликвидаций вырастет (Base+протоколы), EL-аренда станет дешевле комиссии Kairos |
| D3 | **Stability pools** (Felix feUSD на HyperEVM, Liquity v2 BOLD) — пассивный захват ликвидаций депозитом | ★★★☆☆ пассивно (доход = liquidation gains пула, без latency-гонки) | **$10k → $100k** депозита | «Ликвидации без бота» — диверсификация; риск смарт-контракта/депега |
| D4 | **Depeg-инвентарь LST/стейблов** (держать запас для мгновенного выкупа при депегах, без flash-loan-задержек) | ★★☆☆☆ (редкие события, но жирные) | **$50k+** | Дополняет нашу LST-экспертизу (Camelot/Fluid глубина уже мониторится) |
| D5 | **SVR/OEV bid-war на Ethereum** (агрессивные ставки на крупные ликвидации) | ★★☆☆☆ (низкая маржа: recapture rate 80–90% уходит протоколу) | bid-флоут **10+ ETH** | Только вместе с C4 как эскалация |

---

## 3. Стратегии, которые ты не упоминал (найдено в ресёрче)

1. **OEV-аукционы (C4)** — Pyth Express Relay продаёт права на ликвидацию через офчейн-аукцион; Chainlink SVR делает то же для Aave. Это растущая структурная угроза классическим latency-ликвидациям — и одновременно канал входа: списки searcher'ов открыты, онбординг документирован. Если SVR придёт на Arbitrum (Chainlink заявляет cross-chain планы) — наш основной бизнес изменится, лучше быть готовым изнутри.
2. **Governance-triggered волны (A6)** — мониторинг queued-пропозалов Aave/Compound на LT-снижения и freeze. Время исполнения известно заранее с точностью до блока → ноль latency-конкуренции, чистый planning-edge. Кейс rsETH (LT=0.1%) мы уже видели — конкуренты сняли 6 ликвидаций одним Safe-batch.
3. **Morpho pre-liquidations (C5)** — отдельный контракт-слой, многие боты его не покрывают.
4. **Stability pools (D3)** — Liquity-форки (Felix на HyperEVM) платят депозиторам стоимостью ликвидаций; пассивная капитальная стратегия без гонки.
5. **MegaETH как «новый Arbitrum 2021» (B2)** — Aave supply там уже $667M (больше Arbitrum!), а MEV-экосистема моложе нашей экспертизы. Главный риск: real-time чейны проектируют ликвидации сразу аукционными (Avon), не оставляя места классическим ботам. Стоит 2–3-дневного research-spike, не более.

---

## 4. Архитектурный вердикт

### Общий принцип

**Монорепо, одно ядро — но граница изоляции проходит по ЧЕЙНУ, а не по протоколу.**

```
Radar/
├── liquidation_engine_v3/          # как есть: Arbitrum-инстанс
│   ├── core/  cache/  db/  tg/     # ← постепенно выносимое ядро
│   ├── protocols/                  # NEW: aave (рефактор), compound, euler — адаптеры
│   └── chains/arbitrum/            # NEW: sequencer feed, Kairos, RPC-карта
└── (тот же репозиторий)
    └── deploy: ohio  = Arbitrum-процесс (как сейчас)
               base-1 = Base-процесс (тот же код, chain-config)
```

Правила:

1. **Новый протокол на Arbitrum → внутрь v3-процесса.** Причина: oracle-стек, price_cache, nonce-менеджер, broadcast, kill switch и сервер у секвенсера — общие и дорогие. Дублировать их в отдельном проекте = повторить ошибку v2 (две полуживые инфры). Изоляция — на уровне воркеров: свой scanner/adapter, общий fire-путь. Лимит — CPU c6i.large: добавляем протоколы по одному и смотрим на boundary_stats; протокольные сканеры — строго cold path (60s+ poll), они не трогают hot loop.
2. **Новый чейн → отдельный процесс на отдельном сервере, тот же код.** Причина физическая: latency-edge не существует без сервера рядом с секвенсером чейна; общий процесс на двух чейнах невозможен по определению. Но кодовая база одна — Aave-математика, gate chain, TG, DB идентичны; различия инкапсулируются в `chains/<name>/` (feed, broadcast, RPC, контракт-адрес).
3. **Отдельный проект — только для другой парадигмы исполнения** (OEV-аукционы C4, капитальные D1–D5): там нет hot path в нашем смысле, нет смысла тащить 30 воркеров.
4. **Не делать сейчас**: универсальный «фреймворк стратегий» заранее. Выносить ядро в `core/` по мере второго реального потребителя (правило двух).

### Почему не «полностью отдельно, чтобы не пересекалось»

Твоё опасение «грузить друг друга» решается дешевле: (а) протокольные сканеры в cold path с жёстким rate-limit (уже есть механика rpc_cold_pool), (б) chain-экспансия и так уходит на отдельный сервер. Полное разделение проектов даёт изоляцию, но удваивает стоимость владения: два oracle-стека, два TG, два деплой-пайплайна, двойные фиксы багов — это главный налог, который убил v2-мультистратегии.

---

## 5. Рекомендуемая последовательность

| Шаг | Что | Срок | Ожидание |
|---|---|---|---|
| 1 | **A6 governance-монитор** — попутно, почти бесплатно | 0.5–1 нед | Редкие, но «бесплатные» волны |
| 2 | **A1 Compound v3 Arbitrum** — добить задеплоенный контракт (Сессия 2 из плана FlashLiquidatorProtocol) | 1–2 нед | +$ небольшой, но проверка протокольной архитектуры в v3 |
| 3 | **A2 Euler v2 Arbitrum** — если конкуренция всё ещё ~0 (проверить свежим сканом перед стартом: рынок сжался до ~$26M) | 2–3 нед | Эксклюзивная ниша или быстрый отказ |
| 4 | **B1 research-spike Base (3–5 дней)**: замер latency к Base-секвенсеру из разных AZ, flashblocks-стрим, оценка конкуренции по on-chain ликвидаторам Aave-Base | 1 нед | go/no-go для главного шага |
| 5 | **B1 Aave v3 Base** — порт движка | 4–8 нед | Второй «двигатель» на самой большой переиспользуемой базе (~80%) |
| 6 | Параллельно следить: **C4 OEV** (SVR на L2 = сигнал немедленно входить), **B2 MegaETH** (spike после Base) | — | Хедж парадигмы |

Капитальные (D1–D5) — пересмотреть после Base: к тому моменту будет понятно, генерирует ли мульти-chain поток достаточно TX, чтобы D2 (self-Timeboost) и D1 (CEX-DEX с готовой инфрой) имели смысл.

---

## 6. Источники

**Внутренние:** `liquidation_engine_v3/docs/AAVE_PIPELINE_FULL_SCHEMA.md`; v2 аудиты `docs/Фиксы последовательно/Аудиты всех стратегий/` — #21 (oracle-DEX gap, break-even математика), #22 (cross-DEX, 2/5 пар), #23 (backrun), #25/#27 (predictive/pre-attack — отключены), #42 (SVR-монитор), #49/#74/#77 (Compound/Euler: покрытие, nonce P0, «Euler — нулевая конкуренция»), #76 (cross-pair arb: три структурные дыры).

**Веб:**
- [Aave: How Liquidations Perform Under Volatile Conditions](https://aave.com/blog/historical-liquidations) — 75% объёма на Ethereum, 80% событий на L2/altchains, средняя $4–7k вне Ethereum
- [CoinLaw: Aave Statistics 2026](https://coinlaw.io/aave-statistics/) — Aave на 21 чейне; MegaETH $667M / Plasma $521M supply (обогнали Arbitrum и Base)
- [Chainlink SVR Feeds docs](https://docs.chain.link/data-feeds/svr-feeds), [Chainlink: $1.1M+ recaptured](https://x.com/chainlink/status/1960401960663748934), [Aave DAO расширяет SVR](https://chainlinktoday.com/aave-dao-unanimously-approves-expanded-use-of-chainlink-svr/) — SVR: $675M ликвидаций, ~$16M recapture, rate 73→80–90%
- [arXiv: Empirical Analysis of Arbitrum Timeboost](https://arxiv.org/abs/2509.22143) — Kairos выигрывает 75–80% раундов (2026), 94% timeboosted-TX = CEX-DEX arb, вторичный рынок EL-прав схлопнулся
- [Base: Flashblocks Deep Dive](https://blog.base.dev/flashblocks-deep-dive), [Chainstack: Flashblocks on Base](https://docs.chainstack.com/docs/flashblocks-on-base), [arXiv: When Priority Fails — Revert-Based MEV on Fast-Finality Rollups](https://arxiv.org/html/2506.01462v4) — 200ms sub-blocks, priority fee работает только в первом flashblock → latency-игра
- [cyber.fund: Demystifying Fluid — Liquidity Layer and Liquidations](https://cyber.fund/content/fluid-1), [MixBytes: Fluid + Vault](https://mixbytes.io/blog/modern-defi-lending-protocols-how-its-made-fluid-vault) — penalty ~0.1%, ликвидации поглощаются обычными свопами
- [Euler Docs: Liquidation](https://docs.euler.finance/user-guide/liquidation/), [Dutch Liquidation Analysis (Bentley, 2024)](https://docs.euler.finance/Dutch_Liquidation_Analysis.pdf) — reverse Dutch auction, бонусы <0.7%
- [DefiLlama: Euler](https://defillama.com/protocol/euler) ($880M глоб.), [Silo V2](https://defillama.com/protocol/silo-v2) ($410M, осн. Sonic), [HyperLend](https://defillama.com/protocol/hyperlend) (~$540M)
- [Arbitrum DRIP Season 1 Recap](https://blog.arbitrum.io/drip-season-1-recap/) — Arbitrum-рынки: Silo +103%, Fluid $227M, Euler −48% (~$26M), Dolomite −60%
- [Morpho: liquidation-bot (official OSS)](https://github.com/morpho-org/morpho-blue-liquidation-bot), [Morpho: Pre-Liquidations](https://morpho.org/blog/introducing-pre-liquidations-enhanced-loan-management-on-morpho/)
- [Pyth Express Relay: How It Works](https://docs.pyth.network/express-relay/how-express-relay-works), [Integrate as Searcher](https://docs.pyth.network/express-relay/integrate-as-searcher) — аукционы прав на ликвидацию; searchers: Wintermute, Flow Traders, Auros и др.
- [arXiv: Measuring CEX-DEX Extracted Value and Searcher Profitability](https://arxiv.org/html/2507.13023v1) — 3 searcher'а = 75% объёма; <2% block space, >15% block value; капитал на обеих сторонах обязателен
- [eco: What Is HyperEVM (2026)](https://eco.com/support/en/articles/15192000-what-is-hyperevm-hyperliquid-s-evm-layer-for-defi-in-2026) — ликвидации через CLOB-precompiles
- [DEXTools: What Is MegaETH (2026)](https://www.dextools.io/tutorials/what-is-megaeth-parallel-evm-l2-guide-2026) — real-time чейн; Avon: instant liquidation auctions
