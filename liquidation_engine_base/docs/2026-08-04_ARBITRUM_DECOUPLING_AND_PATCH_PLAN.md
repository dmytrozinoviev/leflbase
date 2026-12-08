# le-base: план полной очистки от Arbitrum-артефактов + доработок под Base

**Статус:** Phase 0-4 закрыты; Phase 5 закрыта в объёме §5.1/5.2/5.3/5.3b/5.5/5.6-Morpho +
swap-routing correctness (см. §5.7 "Продолжение сессии 2026-08-05, Morpho-приоритет") —
Uniswap fee-tier таблицы пересобраны под Base, Morpho collateral gap закрыт по census-
данным, phantom-3000 дыра в Morpho-гейте закрыта; **Aave-side эквивалент того же
гейта закрыт §5.8 (2026-08-12)**. ~8 Aave-only структур (§5.6) остаются открытыми.
**Phase 7 (контракт) закрыт по коду 2026-08-12** — см. §7: pay_kairos удалён,
Camelot→Aerodrome SlipStream, два реальных бага в деплой-скриптах (хардкод Arbitrum
WETH/wallet-адресов) найдены и закрыты; фактический mainnet-деплой отложен до явного
подтверждения. **Ревью Phase 7 проведено в тот же день (§7-R):** сама фаза подтверждена
on-chain (селекторы ↔ ABI, интерфейс SlipStream, все 7 пулов, token0-порядок, 402/4),
но найден **🔴 P0-блокер вне её периметра** — адреса Fluid-пулов остались
арбитрумовскими и на Base указывают на ДРУГИЕ пары (weETH→wstETH/ETH,
wstETH→sUSDS/wstETH, ezETH→USDai/USDC), из-за чего venue `fluid`/`split` гарантированно
реверят; код по адресам есть, поэтому проверка «контракт существует» этого не ловит.
**Все 10 пунктов плана фиксов §7-R (Fluid отключён, Aerodrome tick-spacing
fail-closed, seed TVL занулён, deploy.js fail-fast, мёртвые селекторы удалены,
test-guard добавлен) закрыты в тот же день, см. §7-R-B — 402/4, тот же baseline,
Morpho-путь не тронут (весь периметр находки чисто Aave-side). Пункт 7 (не-WETH
выход контракта для LBTC/tBTC) сознательно оставлен Phase 8+.** Mainnet-деплой
по-прежнему не выполнялся. **Все три Phase 6
research-ветки закрыты 2026-08-11**: (a) flashblocks/OEV-relay —
`docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md`: Timeboost-эквивалента на Base нет (единый
централизованный sequencer, никакого multi-builder/bundle API), Flashblocks — сигнал
раннего обнаружения (не аукцион), OEV-relay — тот же Atlas/Chainlink SVR, что на Arbitrum,
просто слабо захвачен; (b) публичный мемпул — `docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`:
гипотеза из исходного аудита **опровергнута** — у Base приватный sequencer-only мемпул как
у Arbitrum, `svr_bundle_detector.py` НЕ требует редизайна стратегии; (c) DEX venue —
`docs/DEX_VENUE_RESEARCH_2026-08-11.md`: Aerodrome SlipStream (форк Uniswap V3, дешёвая
интеграция) рекомендован как второй swap-venue, критично для LBTC (сегодня неликвидируем)
и ещё 4 активов. **Phase 6 implementation, подсессия 1/2 (cleanup+simplify) ЗАКРЫТА
2026-08-11** — см. §6.3: Kairos/Gattaca/Timeboost полностью удалены из Python (не только
отключены), execution path свёден к единственному baseline (path_b), Base block-time
константы в `attack_window_refresh_worker.py` пересчитаны, `svr_bundle_detector.py`
адрес починен. **Ревью этой подсессии проведено отдельной сессией в тот же день и
закрыто (§6.3-R)**: основа подтверждена, но 3 из 4 «попутных фиксов» были неполными
(мёртвый Ankr вместо мёртвой Lava, `/sequencer` падал на первом импорте) и один
пересчёт таймингов ломал predictive-arm — всё дочинено, тесты 377/4 без регрессий.
Оттуда же выделена новая **Phase 6.5 — RPC-карта Base (§6.4)**. Подсессия 2/2
(Flashblocks WS-детект, новый код) ЗАКРЫТА 2026-08-11 (§6.3-B) — preconf-фид на
HTTP `pending`, sequencer_feed удалён, 395/4. **Phase 6.5 сама значительно
продвинута 2026-08-11** (не закрыта — см. §6.4): три RPC-пула + broadcast +
config.py переписаны под живые Base-результаты (не Arbitrum-порт), Alchemy
заведён под RECEIPT/WS_ORACLE/preconf-WS, `docs/RPC_MAP_BASE.md` создан, 400/4;
ревалидация с us-east-1 сделана (пять волн), пулы переприоритезированы.
**Orderflow-leak решение принято и реализовано 2026-08-12** — двухуровневый
broadcast race (PRIMARY 6 / FALLBACK 14), см. §6.4 восьмая волна, 402/4. Phase
6.5 остаётся не закрытой по мелким хвостам (Nodereal-квота, часть keyed-
провайдеров не пере-верифицирована, WSS fallback-ротация, Flashblocks-decode).
**Первый живой dry-run проведён 2026-08-12 (§11)** — контракт задеплоен
(`MORPHO_CONTRACT_ADDRESS`), `dryrun_morpho_demo.py` прогнан против реального
Base-состояния до `[DRY_RUN] FIRE`; попутно найден и закрыт реальный баг
(8/12 Chainlink-фидов — Aave Price-Cap-Adapter без `latestRoundData()` — молчком
теряли цену и в demo, и в боевом `price_worker`/`oracle_tx_worker`), починен
мёртвый `RPC_WARM`-дефолт в `conftest.py`, удалён форк-дубликат `RPC_MAP.md`,
добавлен DEX-spot источник цены для USDe/cbXRP/SOL (Chainlink-фида нет вообще).
Phase 7-8 впереди.
Документ — вход для следующих сессий, каждая Phase ниже рассчитана на отдельную сессию.
**Дата аудита:** 2026-08-04
**Не путать с:** `2026-08-04_FORK_V3_POSTGRES_BASE_CONFIG.md` — это отчёт о том, что УЖЕ
сделано (форк + Postgres + базовый конфиг). Этот документ — план того, что осталось.

---

## 0. Контекст и цель

Форк `liquidation_engine_v3/` → `liquidation_engine_base/` (коммит `fe42e182`) сделал
движок технически запускаемым под Base (Chain ID 8453, Postgres, базовые адреса
Aave/Morpho). Но форк был **rsync-копией всего дерева** — вместе с рабочим кодом
скопировалась вся Arbitrum-специфика: Timeboost/Kairos/Gattaca express-lane логика,
сырой sequencer-фид, Camelot DEX, десятки хардкоженных адресов/констант, исторические
отчёты и аналитика, заточенная под Arbitrum.

Две цели пользователя:
1. **Полная обособленность от v3** — `liquidation_engine_base/` не должен иметь ничего
   общего с Arbitrum-движком: ни общих credentials/wallets/DB (это уже сделано в Phase
   0-1), ни архитектурных допущений, ни мёртвого кода, ни путающих названий (`_v3`,
   `ARB_*`).
2. **Всё что нужно для Base — должно работать.** Это не про урезание функциональности,
   а про замену Arbitrum-специфичных механизмов на Base-эквиваленты там, где они есть, и
   честное удаление там, где эквивалента нет (Timeboost).

Полный grep-аудит (2026-08-04) нашёл **~70 файлов** с упоминаниями Arbitrum/ARB_/
Timeboost/Kairos/Gattaca/sequencer/`_v3`. Разброс огромный: от одной закомментированной
строки до 2500-строчного файла, где вся логика построена на допущении, которого на Base
не существует. Ниже — классификация и план по категориям, каждая — отдельная сессия.

---

## 1. Что уже сделано (Phase 0-2, не переделывать)

Из `2026-08-04_FORK_V3_POSTGRES_BASE_CONFIG.md`:
- Форк директории, новый venv, весь Python-пакет на месте (инцидент с `cache/` и
  `docs/` при rsync — исправлен).
- SQLite → Postgres (`db/schema.sql`, `db/database.py`), 378/382 тестов green.
- `CHAIN_ID` 42161 → 8453 везде, где было захардкожено в обход `config.py`.
- `AAVE_POOL_ADDRESS`, `MORPHO_BLUE_ADDRESS` — подставлены и проверены `get_code()`
  on-chain. `MULTICALL_ADDRESS` не менялся (одинаков на всех EVM-чейнах).
- RPC-пул сведён к 7 précheck-проверенным бесплатным Base-провайдерам.
- Побочный баг в `tg/bot.py` (`getattr` смотрел на несуществующий `ARB_RPC_NATIVE`) —
  починен.
- `timeboost_rounds` таблица убрана из схемы БД.

**Не трогать повторно** — эти файлы помечены `ALREADY_HANDLED` в аудите ниже, если
где-то встретится Arbitrum-упоминание рядом, это просто соседний код, не то же самое.

---

## 2. Аудит: пять категорий находок

| Категория | Что значит | Риск при исправлении |
|---|---|---|
| **RENAME_ONLY** | Название несёт `_v3`/`ARB_`, но логика chain-agnostic | Низкий, механическая правка |
| **DELETE** | Мёртвый артефакт, специфичный для одного Arbitrum-инцидента/периода | Низкий, но необратимо (проверить перед удалением, что не используется) |
| **CONFIG_CONSTANT** | Захардкожена Arbitrum-специфичная константа (адрес, blocks/hour, gas floor) | Средний — нужны Base-данные, ошибка тихо ломает экономику/тайминг |
| **CORE_REWRITE_NEEDED** | Логика построена на допущении, которого на Base нет (Timeboost, отсутствие мемпула, Camelot) | Высокий — нужен research + редизайн, не find-replace |
| **COMMENT_ONLY** | Только текст в комментарии/docstring, ноль влияния на логику | Нулевой, чисто косметика, самый низкий приоритет |

---

## 3. PHASE 3 — Механическая чистка имён (низкий риск, отдельная сессия) ✅ ЗАКРЫТА (2026-08-05)

Цель: убрать `_v3` и `ARB_`-префиксы там, где под ними уже chain-agnostic логика.
Делается grep+rename+re-run tests, без архитектурных решений.

**Итог сессии:** все живые env-переменные `ARB_*` переименованы (префикс просто
убран — `ARB_RPC_WARM`→`RPC_WARM` и т.д., без смены схемы). `_v3`-переименовывать
было нечего: все вхождения оказались внутри файлов, которые целиком удаляются в
Phase 4 (`canary_v3.py`, `competitor_audit_v3.py`, `competitor_latency_v3.py`,
`full_report_v3.py`, `analytics/forensics_0605/`) — их сознательно не трогали, чтобы
не переименовывать то, что через одну сессию будет удалено. Тесты: 378 passed / 4
failed — тот же baseline, что был до сессии (упавшие тесты не в файлах из диффа этой
сессии, см. `tests/test_morpho_discovery.py`, `tests/test_sniper_gates.py` —
предсуществующие, не связаны с переименованием).

### 3.1 Переименовать env-переменные `ARB_*` → generic ✅

Затронутые файлы (имя переменной меняется, **значение уже указывает на Base** в
большинстве случаев — было исправлено в Phase 2):
`config.py` (~40 переменных, строки ~22-79), `main.py`, `analytics/canary_v3.py`,
`analytics/competitor_latency_v3.py`, `analytics/full_report_v3.py`,
`scripts/rpc_stress_test.py`, `services/borrow_scanner.py`, `services/debt_burn_scanner.py`,
`services/rpc_cold_pool.py`, `tests/conftest.py`, `workers/price_worker.py`,
`workers/uniswap_ws_worker.py`.

⚠️ **Отдельно поймать `tests/conftest.py:18`** — там не только имя, но и **значение**
всё ещё Arbitrum: `os.environ.setdefault("ARB_RPC_WARM", "https://arb1.arbitrum.io/rpc")`.
Тесты по факту дефолтятся на живой Arbitrum RPC, если `.env` нет.

Предлагаемая схема имён: `RPC_WARM`, `RPC_EXEC_PRIMARY`, `RPC_NATIVE`, `WSS_EXEC` и т.д.
(без chain-префикса вообще — движок и так однo-чейновый, зачем префикс). Нужно свериться
с `.env` на будущем сервере, чтобы имена совпадали.

**Сделано (2026-08-05):** схема имён — ровно как предложено, просто отрезан
`ARB_`-префикс (`ARB_RPC_WARM`→`RPC_WARM`, `ARB_WS_ORACLE`→`WS_ORACLE`,
`ARB_WSS_EXEC`→`WSS_EXEC` и т.д.) во всех перечисленных файлах, включая
docstring/print/комментарии с именем переменной, не только `os.getenv(...)`.
`tests/conftest.py:18` — исправлены и имя, и значение (теперь
`https://base.llamarpc.com`, тот же дефолт что и `RPC_WARM` в `config.py`).
`analytics/canary_v3.py`, `analytics/competitor_latency_v3.py`,
`analytics/full_report_v3.py` — **сознательно НЕ тронуты**: все три под удаление или
переработку в Phase 4 (см. §4), переименование там было бы выброшенной работой.
Бонусом (вне исходного списка, но напрямую задето рефактором): `contracts/hardhat.config.js`
(`ARB_RPC_URL`/`ARB_RPC_WARM` фоллбэк → `RPC_URL`/`RPC_WARM`, иначе деплой-скрипт молча
терял RPC после переименования в `.env`) и `contracts/tests/morpho_liquidate.test.js`
(комментарий с именем переменной).

### 3.2 Убрать `_v3` / "V3"-брендинг ✅ (нечего переименовывать)

`analytics/canary_v3.py` → `canary.py`, `analytics/competitor_audit_v3.py`,
`analytics/competitor_latency_v3.py`, `analytics/full_report_v3.py` — но см. Phase 4,
часть этих файлов предлагается **удалить**, а не переименовать (слишком насыщены
Arbitrum-константами, дешевле написать заново когда появится Base competitor-история).
`full_report_v3.py` также генерирует "Liquidation Engine V3" в заголовках отчётов
(строки ~562, 992, 998, 1006) — если файл остаётся, поправить и текст отчёта.

**Проверено (2026-08-05):** `grep -rln "_v3\b" --include="*.py"` вне venv нашёл `_v3`
только внутри `canary_v3.py`, `competitor_audit_v3.py`, `competitor_latency_v3.py`,
`full_report_v3.py` и `analytics/forensics_0605/*` — то есть везде, где решение уже
"удалить" (Phase 4), а не "переименовать". Никакого chain-agnostic кода с `_v3`-именем
вне этих файлов не нашлось, переименовывать было нечего.

### 3.3 Мелкие переименования тестов ⚠️ частично (см. ниже)

`tests/test_gas_fire_headroom.py:75` — `config.ARBITRUM_MIN_GAS_PRICE_WEI` переименовать
вслед за константой в `config.py` (см. Phase 5). `tests/test_morpho_calldata.py`,
`tests/test_morpho_fetcher.py` — только комментарии, низкий приоритет.

**Сделано (2026-08-05):** `test_morpho_calldata.py`/`test_morpho_fetcher.py` —
комментарий `# ── Arbitrum token addresses ...` заменён на chain-agnostic формулировку
(адреса там — dummy-фикстуры для offline ABI round-trip, реальный чейн им не важен).
**Сознательно НЕ тронуто:** `test_gas_fire_headroom.py:75` и сама константа
`ARBITRUM_MIN_GAS_PRICE_WEI` (`config.py:597`, + `cache/gas_cache.py`,
`workers/sniper_loop.py`) — это CONFIG_CONSTANT, не RENAME_ONLY: переименование без
Base-значения было бы косметикой поверх неверного числа, план сам относит это к Phase 5
(§5.3). По той же причине не тронут `_ARB_BLOCK_TIME` в `services/receipt_collector.py`
(этого файла вообще не было в исходном списке §3.1 — он найден только по
Phase-3-критерию `grep`, но по содержанию это тоже CONFIG_CONSTANT из §5.2, значение
0.25→2.0 меняется вместе с переименованием в Phase 5, не раньше).

**Критерий готовности Phase 3:** `grep -rn "ARB_\|_v3\b" --include="*.py"` (вне venv) не
находит ничего, кроме сознательно оставленных исторических имён файлов вроде
`liquidation_engine_v3` внутри `docs/*.md` (это ссылки на источник форка, не код).
Full test suite зелёный (тот же baseline 378/382, что и после Phase 1).

**Фактический результат (2026-08-05):** grep-критерий чист, кроме двух сознательных
исключений — `_ARB_BLOCK_TIME` (services/receipt_collector.py, → Phase 5) и `ARB_*`
внутри четырёх analytics-файлов под удаление (→ Phase 4). Test suite: 378 passed / 4
failed, идентично baseline до сессии (упавшие тесты — `test_morpho_discovery.py`,
`test_sniper_gates.py::TestHappyPath` — не в diff'е этой сессии, предсуществующие).
Побочная находка вне scope Phase 3: `docs/RPC_MAP.md` — полностью устаревший
Arbitrum-era документ (озаглавлен "RPC Map — Liquidation Engine V3", описывает
arb1-сиквенсер/Lava/старые `ARB_*`-имена), скопирован форком и с тех пор не
актуализирован под Base. Не правился в этой сессии (это документация, а не код, и
объём правки выходит за рамки "механической чистки имён") — кандидат на
переписывание или архивацию в одной из следующих фаз (ближе к Phase 5, когда
RPC-пул и тайминги под Base устаканятся).

---

## 4. PHASE 4 — Удаление мёртвых артефактов (отдельная сессия, до Phase 5) ✅ ЗАКРЫТА (2026-08-05)

Все перечисленные ниже — специфичны для одного периода/инцидента на Arbitrum, не
имеют смысла на Base, и не импортируются рабочим кодом движка (проверить `grep -rn`
на импорт перед удалением, но по аудиту — это самостоятельные скрипты/отчёты).

**Итог сессии:** все 8 целей из исходной таблицы удалены как есть, без релокации.
Перед удалением `grep -rln` по именам целей вне них самих (исключая venv) нашёл
только self-референсы внутри `competitor_audit_v3.py`/`competitor_latency_v3.py`
(комментарии и `_RESULTS_DIR`, ссылающиеся на собственную же `results_competitor/`)
— ничего внешнего на удаляемые файлы не ссылалось, `tests/` — пусто.
`contracts/artifacts/` добавлена в `.gitignore` целиком (не точечно `build-info/`) и
снята с индекса git (`git rm -r --cached`) — она уже была закоммичена форком
(`fe42e182`).

**Расширение скоупа по ходу сессии (решение пользователя):** после удаления
исходных 8 целей пользователь решил не оставлять `analytics/` вообще ни с чем —
"здесь надо удалить вообще все скрипты и их результаты, они нам не нужны в этой
папке для Base". Это отменяет план §3.2 "переименовать `canary_v3.py` → `canary.py`,
поправить текст отчётов в `full_report_v3.py`" — вместо переименования оба файла
удалены вместе с `liq_pipeline_report.py` и результирующими директориями
`analytics/results/`, `analytics/results_canary/`, `analytics/results_pipeline/`.
Перед удалением проверено `grep -rln` по именам всех трёх скриптов вне себя самих
(исключая venv) — ноль внешних импортов/вызовов, только self-референсы в докстрингах
и упоминания в `docs/*.md` (не код). `analytics/` теперь пустая директория (0 файлов).
Если понадобится competitor-audit/canary/pipeline-отчётность под Base — пишется
заново с нуля, референс на подход остаётся в `liquidation_engine_v3/analytics/`
(тот же монорепо, тот же принцип решения §4 про `competitor_audit_v3.py`/
`competitor_latency_v3.py` — не дублировать "на всякий случай").

`du -sh analytics` — 3.4М → 0Б.

**Второе расширение скоупа (тот же запрос пользователя, продолжение "не хочу
замусорить проект") — `scripts/` и `contracts/scripts/`:** та же логика применена
к оставшимся директориям верхнего уровня. Найдено и удалено 4 артефакта (после
`grep -rln` на внешние ссылки — только самоссылки в докстрингах/help-тексте):
- `scripts/fund_compound_contract.py` — существует только для пополнения
  KAIROS_PAYMENT_ADDRESS в контракте (docstring прямо это подтверждает); target-адрес
  по умолчанию — `0x605E42692...`, деприкейченный Arbitrum-контракт
  ([[project-morpho-phase-c-plan]] фиксирует переезд на `0x807e357f...`). Kairos на
  Base не существует (Phase 6, §6) — скрипт мёртв сейчас, не только после Phase 6.
- `scripts/seed_compound_census_from_v2.py` — one-time миграция census из
  `liquidation_engine_v2.db` (Arbitrum, сервер Ohio) в v3 `protocol_borrowers`; на
  Base нет v2-эквивалента, мигрировать неоткуда. Висящая подсказка на этот скрипт в
  `scripts/dryrun_compound_demo.py:65` заменена на generic "run compound discovery
  first".
- `scripts/results_rpc_stress_test/2026-06-03_11-27_quick.txt` — датированный
  результат замера от 3 июня (арбитрумовский `arb1-CDN`/`arb1-sequencer`, блок
  469M), той же природы, что уже удалённый `full_report_2026-06-05_14-24.md`;
  директория авто-регенерируется при следующем запуске `rpc_stress_test.py`
  (сам скрипт — живой, chain-agnostic, не трогали).
- `contracts/scripts/migrate_eth.py` — docstring прямо говорит `cd
  liquidation_engine_v2/contracts`, содержит захардкоженный Arbitrum Alchemy RPC
  URL с API-ключом в открытом виде. Полностью v2/Arbitrum-специфичный
  one-off инструмент, нулевая связь с le-base.

**Сознательно НЕ тронуто в `scripts/`/`contracts/`:** `fund_compound_wallets.py`
(живой, но с Arbitrum-специфичным комментарием про intrinsic gas — это уже
запланированный первый пункт Phase 5, §5.3, не Phase 4); `rpc_stress_test.py` (живой
chain-agnostic бенчмарк, комментарий "Arbitrum defaults, unverified on Base" — тоже
Phase 5); `contracts/src/*.sol`, `deploy.js`, `deploy_protocol.js`,
`deploy_protocol_morpho.js`, `fork_liquidation_test.js` — это не мёртвые артефакты,
а живая деплой-инфраструктура для того же контракта, что уже во `src/`; Kairos/
Camelot-упоминания в них ждут Phase 6/7 (редизайн execution + swap-venue research),
удаление сейчас снесло бы единственный работающий деплой-путь без замены.

**`tests/` — проверено, не тронуто:** только 4 файла из 28 упоminают Kairos/Gattaca/
Timeboost/Camelot/Arbitrum (`test_sniper_broadcast.py`, `test_gas_fire_headroom.py`,
`test_corr_reverse_false_positive.py`, `test_phase5_fixes.py`), и это отдельные
test-функции внутри chain-agnostic файлов, привязанные к коду (`sniper_broadcast.py`,
`gattaca_sender.py`), который **ещё не удалён** — он попадает под полный редизайн в
Phase 6 (§6), не под Phase 4. Пользователь подтвердил (2026-08-05): оставить эти
тесты до Phase 6, чтобы не резать покрытие живого кода, который прямо сейчас
исполняется в проде-аналоге.

Тесты (после всех удалений этой сессии): 378 passed / 4 failed, тот же baseline,
что и после Phase 3 (`test_morpho_discovery.py` ×2,
`test_sniper_gates.py::TestHappyPath` ×2) — предсуществующие, не в diff'е этой
сессии.

| Путь | Размер | Причина удаления |
|---|---|---|
| `analytics/forensics_0605/` (вся директория) | ~588К | Форензика одного инцидента 2026-06-05 на Arbitrum, хардкод Alchemy-ключа и Arbitrum-адресов, ссылки на `liquidation_engine_v3/logs/` |
| `analytics/results_competitor/` (вся директория) | ~2.8М | Дампы competitor-audit за июнь 2026, Arbitrum-only |
| `analytics/results/full_report_2026-06-05_14-24.md` | — | Датированный отчёт, ссылка на старый SQLite-путь |
| `analytics/competitor_audit_v3.py` (1892 строк) | — | Насыщен Arbitrum-константами (Chainlink feed map, Arbiscan, Uniswap fee tiers, хардкод сравнительных цифр из июньского замера на Ohio) — дешевле переписать с нуля под Base, когда появится история конкурентов |
| `analytics/competitor_latency_v3.py` (995 строк) | — | То же самое |
| `analytics/COMPETITOR_AUDIT_README.md` | — | Компаньон-документ к вышеуказанным |
| `STRATEGY_EXPANSION_RESEARCH_2026-06-12.md` | 156 строк | Сам себя классифицирует: секция "Arbitrum-специфика" помечена автором как "❌ Не переносится"; вытеснен précheck-документами форка |
| `contracts/artifacts/build-info/*.json` | часть 3.3М `artifacts/` | Hardhat compiler cache, авто-регенерируется `npx hardhat compile`; добавить в `.gitignore` вместо точечной чистки |

**Решено (2026-08-04, сессия 2) — `competitor_audit_v3.py`/`competitor_latency_v3.py`:**
просто удалить, без релокации в `le-base/research/` как референс — оригинал никуда не
девается, он остаётся в `liquidation_engine_v3/`, которая как была, так и есть
директория внутри того же монорепо Radar. Дублировать незачем — если понадобится
структура/подход как референс, он на расстоянии одного `cd ../liquidation_engine_v3`.

**Критерий готовности Phase 4 (фактический, 2026-08-05):** директории из таблицы
выше отсутствуют, `contracts/artifacts/` явно в `.gitignore` и снята с git-индекса;
`analytics/` пуста (0 файлов — весь каталог, не только 8 исходных целей, см.
"Расширение скоупа" выше); тесты не ссылаются на удалённые файлы (`grep -rn
"forensics_0605\|competitor_audit_v3\|competitor_latency_v3\|canary_v3\|
full_report_v3\|liq_pipeline_report"` по `tests/` — пусто); full suite 378/382,
baseline не изменился.

---

## 5. PHASE 5 — Данные и константы под Base (средний риск, самая объёмная сессия) ⚠️ ЧАСТИЧНО ЗАКРЫТА (2026-08-05)

Это не переименование, а **исследование + подстановка реальных Base-значений**. Каждый
пункт нужно проверять on-chain/по официальным address book, не угадывать (тот же принцип,
что уже применялся к `AAVE_POOL_ADDRESS`/`MORPHO_BLUE_ADDRESS` в Phase 2).

### 5.1 Ещё не заполненные адреса (уже помечены как TODO в Phase 2)
- `AAVE_DATA_PROVIDER` — Base `PoolDataProvider`, взять из официального Aave address book.
- Compound Comet market addresses (USDC/WETH на Base) — `services/compound_positions_fetcher.py:59-90`
  (`COMPOUND_MARKETS`, `COLLATERAL_ADDRESSES`) — адаптер нефункционален на Base, пока
  это не заполнено.
- `BALANCER_VAULT_ADDRESS` (`config.py:~1450-1497`) — проверить, что Balancer V2 Vault
  на Base на том же адресе (не гарантировано, в отличие от Multicall3).
- Uniswap V3 Factory (`workers/dex_liquidity_worker.py:70`, `_FACTORY_ADDR`) — тоже
  **не гарантирован** идентичным на всех чейнах, нужна отдельная проверка (в отличие от
  Multicall3, который специально деплоится детерминированно).

### 5.2 Blocks/timing constants, калиброванные под Arbitrum 0.25s блоки

Base — 2s блоки (в ~8 раз медленнее). Каждая константа ниже даёт **неправильный
интервал времени**, если её не пересчитать:

- `SWEEPER_MIN_SUB1_AGE_SEC = 0.5` (`config.py:493`) — "≥2 блока Arbitrum" → на Base
  2 блока = 4s, не 0.5s.
- `_ARB_BLOCK_TIME = 0.25` (`services/receipt_collector.py`, используется в `ahead_ms`
  тайминге) → 2.0.
- `BLOCKS_PER_HOUR = 14_400` (`analytics/full_report_v3.py:75`, и похожие lookback-окна
  в `services/bootstrap_borrowers.py:31`, `services/borrow_scanner.py:54`,
  `services/compound_discovery.py:53`, `services/morpho_discovery.py:58,73`) → на Base
  1800 блоков/час. Если оставить 14_400 как "количество блоков", окно поиска станет
  **в 8 раз короче по времени**, чем задумано — тихая деградация покрытия, ровно того
  типа, что уже один раз ловили на v3 ([[project-coverage-gap-deepscan-starvation]]).
- `EXECUTION_COOLDOWN_MS=150.0` (`core/unified_opportunity_engine.py:59`) — комментарий
  "предотвращает несколько tx в одном Arbitrum-блоке (~250ms)"; не баг, но стоит
  пересчитать под 2000ms блок Base.

### 5.3 Gas economics

- `ARBITRUM_MIN_GAS_PRICE_WEI = 0.020e9` (`config.py:~595-597`, дублируется в
  `cache/gas_cache.py`, `workers/decision_worker.py:45`) — нужен Base-эквивалент
  минимального gas price + переименование константы.
- `GAS_MULTIPLIER_NORMAL` и cooldown-константы (`config.py:620-727`) — комментарии
  ссылаются на "Arbitrum Nitro списывает actual base fee" — модель комиссий Base
  отличается (EIP-1559 + отдельная L1 data fee), нужна ре-верификация, не копи-паст.
- `scripts/fund_compound_wallets.py:60` — "Arbitrum simple transfers need >21000
  intrinsic gas (L1 calldata component)" — это Arbitrum Nitro-специфичный квирк
  газ-эстимейта; на Base L1 data fee считается отдельно от L2 gas limit. Если это
  скопировано в реальную логику расчёта лимита газа (не только комментарий) — может
  тихо сломать транзакции. **Проверить первым делом**, это единственный пункт в Phase 5
  с риском прямого падения tx, а не только неточной экономики.
- `CASCADE_MIN_PROFIT_USD=0.75` (`analysis/adaptive_threshold_engine.py:9`) — выведено
  из "Arbitrum gas ~$0.05"; может случайно остаться верным (Base тоже дешёвый), но не
  проверено.

### 5.4 Данные о рынке/фидах (нужен реальный research, не догадка)

- `THEGRAPH_SUBGRAPH_ID` (`config.py:103`) — сейчас "Aave v3 Arbitrum" subgraph.
- `services/compound_subgraph_sync.py:4,10` — Messari "Compound V3 Arbitrum" subgraph.
- `services/subgraph_sync.py:8` — Aave v3 Arbitrum-scoped subgraph.
- Chainlink feed table + collateral/debt whitelist + Uniswap fee-tier table
  (`config.py:814-1200`, крупнейший по объёму пункт) — все адреса "(Arbitrum One)".
  ARB governance token, часть LST-адресов (weETH/rETH/ezETH могут отличаться по
  ликвидности на Base) — нужен полноценный повтор той работы, что уже делалась для
  Arbitrum whitelist ([[project-aave-compound-collateral-whitelist-gap]],
  [[project-morpho-rwa-tail-unliquidatable]]), но для Base-рынка. Возможно, стоит
  переиспользовать census-данные из précheck (`le-base/research/census/`).
- `cache/price_cache.py:15,74-76`, `workers/cex_price_worker.py:43-44,134` — факты вида
  "у cbETH нет Chainlink-фида на Arbitrum" нужно перепроверить на Base (может отличаться
  в любую сторону).
- `analysis/dex_liquidity_model.py:26-73` — статическая таблица `_POOL_TVL` (WETH/USDC,
  WBTC, wstETH, **ARB** (не существует на Base), weETH, rETH, ezETH, tBTC) — целиком
  Arbitrum-данные, нужен Base-эквивалент по каждому активу.

### 5.5 URL-паттерны для читаемых логов/уведомлений

`main.py:421-422`, `tg/notifier.py:413,424-425`, `analytics/liq_pipeline_report.py:357-358`
— функции вида "RPC URL → человекочитаемый лейбл" матчат подстроки
`"arb1.arbitrum"`/`"sequencer.arbitrum"`. Ни одна не совпадёт с Base URL
(`mainnet.base.org` и т.д.) → в логах/Telegram RPC будет отображаться нераспознанным.
Не критично функционально, но стоит поправить в этой же сессии, раз уже трогаем
соседние constants.

**Критерий готовности Phase 5:** каждый адрес из 5.1 подтверждён `get_code()` on-chain
(как уже сделано для Aave Pool/Morpho Blue); `grep -rn "14_400\|0\.25\b" ` по
временным константам — ноль незакрытых; отдельный smoke-тест "минимальный transfer с
реальным gas estimate на Base testnet/mainnet проходит" закрывает пункт про intrinsic
gas.

### 5.6 Фактический итог сессии (2026-08-05)

Порядок соблюдён (5.3 intrinsic gas → 5.1 адреса → 5.2 timing → 5.3 gas economics → 5.5
URL-паттерны → 5.4 данные рынка). Все on-chain-факты проверены `cast`/`WebFetch` напрямую
(mainnet.base.org + explorer.thegraph.com + GitHub), не по памяти. Тесты: 378 passed / 4
failed — тот же baseline, что после Phase 4 (после исправления 8 регрессий, которые внесли
сами правки этой сессии — см. ниже).

**✅ Полностью закрыто, on-chain-verified:**
- §5.3 (fund_compound_wallets.py): логика `gas_limit` уже была безопасна (`estimate_gas()×1.5`
  + фоллбэк 300k, без хардкода 21000) — поправлены только вводящие в заблуждение комментарии.
- §5.1 адреса: `AAVE_DATA_PROVIDER` (кросс-сверено `Pool.ADDRESSES_PROVIDER()` ==
  `DataProvider.ADDRESSES_PROVIDER()`), Compound Comet USDC/WETH markets + полный реальный
  список collateral-активов (`numAssets()`/`getAssetInfo()` — 5 активов в USDC-маркете, 8 в
  WETH-маркете, включая LRT'ы которых не было на Arbitrum: cbETH/ezETH/weETH/wrsETH/
  wsuperOETHb), `BALANCER_VAULT_ADDRESS` (тот же адрес живой на Base, подтверждено
  `getProtocolFeesCollector()`), Uniswap V3 Factory (подтверждено реальным `getPool`
  WETH/USDC).
- §5.2 timing: `SWEEPER_MIN_SUB1_AGE_SEC` 0.5→4.0, `_ARB_BLOCK_TIME`→`_BLOCK_TIME` 0.25→2.0,
  `EXECUTION_COOLDOWN_MS` 150→1200, lookback-константы в 4 discovery/bootstrap-файлах
  (`BOOTSTRAP_LOOKBACK`, `HTTP_INITIAL_LOOKBACK`, `MAX_CATCHUP_BLOCKS`,
  `_INITIAL_LOOKBACK`×2) пересчитаны на тот же временной интервал под блок 2s (8×
  Arbitrum-значений). Сознательно НЕ тронут `workers/attack_window_refresh_worker.py`
  (те же 0.25s-константы) — файл целиком в скоупе Phase 6 (Kairos-редизайн), трогать его
  timing отдельно от EL-логики означало бы делать работу дважды.
- §5.3b gas economics: `ARBITRUM_MIN_GAS_PRICE_WEI`→`BASE_MIN_GAS_PRICE_WEI`
  (0.020→0.005 gwei, подтверждено `eth_feeHistory` за 300 блоков — плоский пол). **Важная
  находка:** "overpay бесплатен" — это специфика Arbitrum Nitro, НЕ общее свойство EIP-1559;
  движок шлёт legacy (type 0) tx, и на Base (ванильный EIP-1559 OP-stack) полная
  `gasPrice` реально списывается, а не только actual base fee. `GAS_FIRE_FLOOR_WEI`/
  `GAS_FIRE_MAX_WEI` пересчитаны пропорционально новому минимуму (25×/150×), чтобы не
  overpay-ить в 100 раз по умолчанию, но сама floor/cap-модель осталась Arbitrum-калибровкой
  поверх недействующего допущения — отдельного пересмотра (или перехода на EIP-1559 typed
  tx, где overpay снова безопасен) не делали, см. предупреждение в `config.py` у
  `GAS_FIRE_HEADROOM`. То же самое отражено в `CASCADE_MIN_PROFIT_USD` (не пересчитан, но
  явно помечен как непроверенный: execution-only оценка ≈$0.45 — уже 60% от порога $0.75,
  L1 data fee сверху не оценивалась).
- §5.5 URL-паттерны: `main.py`, `tg/notifier.py`, `tg/bot.py` (третья аналогичная функция,
  не названная в исходном плане, найдена и поправлена по аналогии) — реальные лейблы под
  7-провайдерный Base-пул (llamaRPC/Base Native/Ankr/dRPC/publicnode/1RPC/Alchemy).
  `analytics/liq_pipeline_report.py` из исходного списка уже не существует (удалён в Phase 4).
- §5.4 (частично): THEGRAPH_SUBGRAPH_ID (Aave v3 Base) — подтверждено ДВУМЯ независимыми
  способами: explorer.thegraph.com показывает "Aave V3 Base"/network "base", И
  `le-base/research/census/aave_base_census.py` уже успешно запрашивал этот же ID
  до форка (92,746 реальных заёмщиков). **Compound subgraph ID оставлен пустым, не угадан**
  — реестр Messari (`decentralized_network_deployments.csv`) содержит баг: строки
  `compound-v3-base` и `compound-v3-ethereum` указывают на ОДИН И ТОТ ЖЕ ID, который
  live-проверкой оказался "Compound V3 Ethereum"/mainnet, а не Base. Реальный рабочий
  Base-субграф (papercliplabs, `2hcXhs36pTBDVUmk5K2Zkr6N4UYGwaHuco2a6jyTsijo`, уже
  использован précheck'ом) существует, но с другой схемой (не Messari
  `Position(side=BORROWER)`, который ожидает `compound_subgraph_sync.py`) — принятие
  требует переписать GraphQL-запрос, не просто подставить ID.
  `COMPOUND_SUBGRAPH_ENABLED=False` до отдельной сессии.
  `CHAINLINK_FEEDS`/`COLLATERAL_WHITELIST`/`DEBT_TOKENS`/`STABLECOINS` — **полностью
  перестроены с нуля** из реального Aave v3 Base on-chain state: `Pool.getReservesList()`
  → 15 резервов → `AAVE_DATA_PROVIDER.getReserveConfigurationData()` (LT/LB/decimals) +
  `PriceOracle.getSourceOfAsset()` (реальные Chainlink-совместимые фиды, все — "Capped"
  прямые USD-фиды на 8 decimals, в отличие от Arbitrum, где LST-фиды были ETH-ratio и
  требовали композиции в `price_worker.py`). Base-рынок Aave резко отличается от
  Arbitrum: только 5 из 15 резервов реально заимствуемы (WETH/USDC/cbBTC/GHO/EURC против
  12 на Arbitrum), нет ARB/LINK/USDT/DAI/FRAX/LUSD-резервов вообще, зато есть LRT'ы
  (ezETH/weETH/wrsETH) и LBTC/EURC/syrupUSDC, которых на Arbitrum не было.
  `WETH_ADDRESS`/`WBTC_ADDRESS` (→cbBTC)/`USDC_ADDRESS`/`USDT_ADDRESS` тоже обновлены на
  реальные Base-адреса (USDT существует на Base хоть и не листингован в Aave — подтверждено
  `symbol()`/`decimals()`). `DEEP_SCAN_LOW_VOL_COLLATERAL` пересобран под реальный
  Base-набор (safe-by-default: пропущенный символ падает в ШИРЕ полосу, не уже).

**⛔ НЕ сделано в этой сессии, сознательно оставлено на отдельную сессию (см. также
предупреждающие комментарии в самом коде на местах ниже):**
- `UNISWAP_FEE_TIERS` + `MULTI_HOP_PATHS` (`config.py`, самый большой блок, ~500 строк) —
  всё ещё 100% Arbitrum-данные (символы вроде ARB/LINK/FRAX/LUSD/DAI/USDC.e на Base не
  существуют как Aave-резервы). Починка требует запроса Uniswap V3 Factory.getPool() +
  реальной проверки глубины по каждой реальной Base-паре — то самое swap-venue research,
  что уже отдельно заскоупено в §6.1 ниже. Код падает безопасно: `profit_router.py` берёт
  тариф через `.get()` (не индексацией) — отсутствующая пара просто блокирует конкретную
  ликвидацию, не роутит через несуществующий/неверный пул.
- `analysis/dex_liquidity_model.py` `_POOL_TVL` — тоже 100% Arbitrum-данные, но это только
  cold-start seed: `_DEFAULT_TVL=$5M` фоллбэк + `dex_liquidity_worker.py` (чей Factory-адрес
  уже починен в этой сессии) перезаписывает реальными live-данными каждые 60s в проде.
- `workers/cex_price_worker.py` — найдено, что cbETH-специфичный CEX-фоллбэк (весь
  degraded-oracle-gate механизм вокруг него) был построен вокруг отсутствия
  Chainlink-фида для cbETH НА ARBITRUM; на Base такой фид ЕСТЬ (уже в `CHAINLINK_FEEDS`).
  Это архитектурное упрощение, не подстановка данных — не сделано, только
  задокументировано предупреждением в файле.
- Ещё ~10 привязанных к устаревшим символам структур по всему `config.py`
  (`LST_COLLATERAL_SYMBOLS`, `SAME_ASSET_SYMBOLS`/`SAME_ASSET_INTERMEDIATE_SYMBOL`,
  второй похожий на `UNISWAP_FEE_TIERS` блок ~line 1580, `THIN_RESERVE_SYMBOLS`,
  `DUAL_AGGREGATOR_ASSETS`, `SVR_AFFECTED_ASSETS`, `GMX_PYTH_SIGNAL_ASSETS`,
  `BALANCER_LIQ_DEBT_V2_ASSETS`) — найдены, не тронуты, каждая требует того же
  "какие реальные пары/активы актуальны на Base" анализа, что уже сделан для
  `COLLATERAL_WHITELIST`/`DEBT_TOKENS`. Не находятся в безопасном "fail-closed" по
  умолчанию тем же образом, каким являются `UNISWAP_FEE_TIERS`/`_POOL_TVL` — не
  проверялось по каждой структуре отдельно, это первое, с чего стоит начать
  следующую сессию по Phase 5.

**Побочные регрессии, найденные и исправленные ДО коммита (не остались в дереве):**
изменение `SWEEPER_MIN_SUB1_AGE_SEC` и `STABLECOINS`/`COLLATERAL_WHITELIST` сломало 8
тестов (`tests/test_sniper_gates.py` sweeper-фикстуры на старом 0.5s-таймере;
`tests/test_morpho_fetcher.py`/`test_morpho_hardening.py` — dummy-адреса токенов и
`STABLECOINS` состав, от которых реально зависит `market_for_pair`/`confirmed_price`,
вопреки комментарию "chain-agnostic dummy fixtures"). Все 8 исправлены в этой же сессии
(тестовые фикстуры пересчитаны под новые Base-значения, `USDT`/`DAI` возвращены в
`STABLECOINS` + добавлены в `COLLATERAL_WHITELIST` как 0/0-заглушки — они не резервы Aave
Base, но реальные Base-токены, которые могут встретиться в permissionless Morpho-рынках).

---

## 5.7 Продолжение сессии (2026-08-05) — Morpho-приоритет + swap-routing correctness

Пользователь напомнил: **Morpho Blue — приоритетный протокол, запускается в проде первым**
(Aave/Compound — add-on после валидации Morpho, précheck-документ). Предыдущая сессия
§5.6 перестроила `COLLATERAL_WHITELIST`/`DEBT_TOKENS` **только из Aave v3 Base резервов**
— эта сессия закрыла разрыв, который это создало для Morpho, и попутно нашла более
фундаментальную находку, которая меняет оценку §5.6.

### Находка №1: §5.6 ошибочно утверждал "безопасное падение" — это не так

`config.get_swap_path_info()` (`config.py`) при отсутствии пары в `UNISWAP_FEE_TIERS`
**не блокирует ликвидацию** — тихо подставляет фиктивный **fee=3000 пул** и возвращает
валидный route dict. Это уже было описано как риск в комментарии
`core/adapters/morpho_adapter.py` (`has_swap_route()`), но покрывалось только для Morpho
(гейтом по whitelist-членству — который тоже не проверял наличие реальной fee-tier
записи). Aave-путь (`profit_simulator.py`) вообще не имеет эквивалентного гейта — бьёт
даже по уже "закрытым" в §5.6 активам (cbETH/cbBTC/ezETH/GHO/wrsETH/USDbC не имели ни
одной записи в fee-tier таблице). **Aave-side фикс НЕ сделан в этой сессии** (см.
"Осталось" ниже) — только Morpho-side.

### Находка №2: Morpho collateral gap — census vs whitelist

`services/morpho_discovery.py`/`core/adapters/morpho_adapter.py` фильтруют Morpho-рынки
по членству в `COLLATERAL_WHITELIST` (Aave-производном). Сверка с реальным census
(`le-base/research/data/morpho_base_census.json`, 179 живых рынков, $2.62B долга,
собран précheck'ом 2026-08-03/04) по агрегату `collateral → debt_usd` показала: активы
>$1M ($245.7M-$2.07M) полностью отсутствовали в whitelist — движок их молча не отслеживал.

**Разобрано по каждому кандидату** (blue-api.morpho.org GraphQL для реальных адресов +
`cast`-верификация symbol()/decimals() + Uniswap V3 Factory.getPool() по всем 4 fee-тирам
+ dexpaprika для реальной глубины ликвидности — тот же принцип, что уже применялся к
адресам в §5.2):

| Символ | Census debt_usd | Вердикт | Причина |
|---|---|---|---|
| **USDe** (Ethena) | $245.7M | ✅ добавлен | Реальный, ~$1.0M Uniswap V3 ликвидности (fee=500) |
| **cbXRP** | $35.7M | ✅ добавлен | Реальный, ~$41.3k Uniswap V3 (fee=10000) — тонко, основная глубина ($700k+) на Aerodrome, не интегрирован (§6.1) |
| **SOL** | $3.65M | ✅ добавлен | Реальный, ~$75.6k Uniswap V3 (fee=3000) — тонко, глубже на PancakeSwap/Aerodrome |
| **mGLO** | $33.0M | ❌ отклонён | Midas RWA-фонд — **ноль** Uniswap V3 пулов вообще (любой fee-тир); тот же паттерн, что Arbitrum RWA-хвост |
| **RSS** | $18.3M | ❌ отклонён + задокументирован | Контракт называется "elephanToken", 25 почти идентичных рынков с "круглыми" повторяющимися цифрами долга ($41.33M×15, $8.27M×6), **collateralAssetsUsd=null при огромном borrowAssetsUsd** (до $200M) — классический fake-oracle/wash-debt паттерн, тот же класс, что HERMES (см. ниже) |
| **USR** (Resolv) | $8.97M | ❌ отклонён | Реальный протокол, но <$10 Uniswap V3 ликвидности на всех тирах (реальная активность на Aerodrome); плюс census-рынок сам аномален (collateral $198k ≪ borrow $9.19M — похоже на legacy bad debt) |
| **cbADA** | $2.31M | ❌ отклонён | <$100 Uniswap V3 ликвидности (не показывается даже в топ-10 dexpaprika) |
| **cbDOGE** | $2.07M | ❌ отклонён | Максимум $278 Uniswap V3 ликвидности |
| **HERMES** | $850M залога (не в таблице выше — уже был известен по первому проходу) | ❌ отклонён, задокументирован | 25 рынков с теми же "круглыми"-повторяющимися цифрами, что RSS — фактически тот же паттерн, HERMES был найден первым и навёл на подозрение, из-за которого RSS тоже перепроверили |

Длинный хвост $100k–$1M (steakUSDC/JitoSOL/FUSD/cbLTC/uniBTC/superOETHb/yoUSD/
wsuperOETHb) **не исследован** — отложено, слишком мелко для этой сессии, тот же принцип,
что уже применялся к Arbitrum RWA-хвосту.

**Добавлено в код:** `USDe`/`cbXRP`/`SOL` → `COLLATERAL_WHITELIST` (0/0 liq_threshold —
Morpho не читает эти поля, LLTV идёт он-чейн по-рынку) + `UNISWAP_FEE_TIERS`.
`MORPHO_COLLATERAL_WHITELIST` **оставлен пустым** — важный урок этой сессии: это
**замещающий**, не дополняющий allowlist (`has_swap_route()`: `if wl: return coll_sym in
wl`), заполнение его только тремя новыми символами **сломало все остальные** Morpho-активы
(WETH/cbETH/wstETH/… — 18 упавших тестов), пришлось откатить. Три новых актива уже
покрыты через `COLLATERAL_WHITELIST`-фоллбэк, как и всё остальное.

### Фикс №1: `has_swap_route()` теперь требует реальную fee-tier запись

`core/adapters/morpho_adapter.py` — гейт раньше проверял только whitelist-членство.
Теперь дополнительно требует `(coll_sym, loan_sym)` или обратную пару в
`UNISWAP_FEE_TIERS`, либо запись в `MULTI_HOP_PATHS`, либо `coll_sym == loan_sym`
(same-asset, свопа не требует). Закрывает именно ту дыру, которую предыдущая сессия
описала в комментарии, но не закрыла.

### Фикс №2: `UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS`/`TRIPLE_HOP_PATHS`/`BACKRUN_ALT_SELL_FEE`
пересобраны под весь текущий Base whitelist

Не только Morpho-кандидаты — весь `COLLATERAL_WHITELIST` (17 активов) против
USDC/WETH/cbBTC (99.9%+ реального loan-side объёма по census). Метод: `Factory.getPool()`
через `cast` по всем 4 fee-тирам + dexpaprika для реальной глубины, лучший тир побеждает.
Скоуп **ограничен** USDC/WETH/cbBTC как debt-таргетами — GHO/EURC-as-debt и полное
покрытие cbBTC-as-debt не проверялись. `TRIPLE_HOP_PATHS` — опустошён (единственная старая
запись была `wstETH→LUSD`, LUSD не существует на Base). `BACKRUN_ALT_SELL_FEE` — оставлены
только 2 верифицированные записи (`WETH/USDC`, `wstETH/WETH`), остальное (WBTC-as-symbol,
ARB) — мертвецы, убраны, не гаданы.

**LBTC** — сознательно **без** fee-tier записи: `cast` подтвердил существование пулов
(USDC/WETH/cbBTC, разные тиры), но у ВСЕХ — нулевая/около-нулевая реальная ликвидность
(единственный значимый пул LBTC — LBTC/cbBTC на Aerodrome, $3.49M, не интегрированная
venue). Это значит: LBTC уже в `COLLATERAL_WHITELIST` (добавлен в §5.2 как реальный Aave-
резерв) **не имеет рабочего swap-пути прямо сейчас** — риск для Aave-пути ровно того же
класса, что Находка №1 выше (нет гейта, тихо упадёт в phantom-3000).

### Фикс №3: `workers/dex_liquidity_worker.py` — захардкоженные Arbitrum-адреса

Три блока (`_WETH_ADDR`, `_LST_WETH_PAIRS`, `_WBTC_ADDR`/`_TBTC_ADDR`) содержали
Arbitrum-адреса, из-за которых live TVL polling для LST/BTC-пар был нефункционален на
Base несмотря на то, что сам Factory-адрес был исправлен ещё в §5.2. Исправлено на
реальные Base-адреса + верифицированные fee-тиры (wstETH/WETH=100, weETH/WETH=100,
tBTC/cbBTC=100). rETH-пара **убрана целиком** — на Aave v3 Base нет rETH-резерва вообще.
`is_primary` флаг (влияет только на то, перезаписывает ли live TVL статический seed —
не корректность свопа) оставлен консервативным `False` без изменений: token0-порядок
адресов на Base отличается от Arbitrum (weETH/tBTC теперь сортируются НИЖЕ WETH/cbBTC,
на Arbitrum было наоборот), но полный пересмотр требует чтения `_build_token0_map`/
balanceof_tvl-хендлера в деталях — не сделано, задокументировано как открытый вопрос
прямо в коде.

**Побочная находка, НЕ тронута (осознанно, вне скоупа):** тот же файл содержит
`_CAMELOT_LST_POOLS`/`_CAMELOT_WETH_ADDR`/`_FLUID_RESOLVER_ADDR`/`_FLUID_LST_POOLS` — все
с Arbitrum-адресами Camelot/Fluid. Это не "тот же DEX, другой адрес" случай (как
Uniswap V3 Factory был) — Camelot физически не задеплоен на Base (подтверждено в Phase 6
аудите §6), Fluid-присутствие на Base не проверялось. Требует research-решения "заменить/
убрать", не find-replace — правильно остаётся в Phase 6 (§6.1 swap-venue research).

### Что осталось открытым после этой сессии

- ~~**Aave-path эквивалент `has_swap_route()`-гейта**~~ — **закрыто 2026-08-12**, см. §5.8.
- **8 Aave-only структур из §5.6** (`LST_COLLATERAL_SYMBOLS`, `SAME_ASSET_SYMBOLS`,
  `THIN_RESERVE_SYMBOLS`, `DUAL_AGGREGATOR_ASSETS`, `SVR_AFFECTED_ASSETS`,
  `GMX_PYTH_SIGNAL_ASSETS`, `BALANCER_LIQ_DEBT_V2_ASSETS`) — подтверждено (Explore-агент,
  2026-08-05): ноль ссылок из `morpho_*.py`, все чисто Aave-путь. Сознательно отложены —
  не блокируют Morpho prod-запуск.
- Длинный хвост Morpho-коллатералей $100k-$1M (см. таблицу выше) — не исследован.
- GHO/EURC-as-debt-target и полное cbBTC-as-debt покрытие в `UNISWAP_FEE_TIERS` — не
  верифицировано (малый объём по census, не приоритет).
- `is_primary` token0-логика в `dex_liquidity_worker.py` LST/BTC-пар — не пересмотрена под
  новый порядок адресов Base (см. Фикс №3).
- Camelot/Fluid-упоминания в `dex_liquidity_worker.py` — остаются на Phase 6.

**Тесты: 378 passed / 4 failed** — тот же baseline, что и после §5.6 (ноль новых
регрессий; `has_swap_route()`-фикс изначально вызвал 18 падений из-за случайного сужения
`MORPHO_COLLATERAL_WHITELIST` — откачено до `[]`, найдено и исправлено в этой же сессии
до коммита).

---

## 5.8 Aave-side phantom-3000 гейт ✅ ЗАКРЫТО (2026-08-12)

Закрыт открытый пункт §5.7: `config.py` получил `has_verified_swap_route(coll_sym,
debt_sym)` — общая функция, отвечающая ровно на вопрос "вернёт ли
`get_swap_path_info()` для этой пары реальный маршрут (TRIPLE_HOP_PATHS/
MULTI_HOP_PATHS/UNISWAP_FEE_TIERS), или тихо подставит phantom fee=3000". Same-asset
(coll==debt) — всегда `True` (свопа не требуется).

`core/adapters/morpho_adapter.py has_swap_route()` теперь делегирует хвостовую
проверку в `config.has_verified_swap_route()` вместо дублирования той же логики —
попутно закрыт мелкий пробел: старая Morpho-проверка не смотрела в
`TRIPLE_HOP_PATHS` вообще (сейчас там пусто, поведенческого отличия ноль, но для
будущих triple-hop записей раньше был бы ложный skip).

`analysis/profit_simulator.py` (Aave-путь) — добавлен `_has_real_swap_route` сразу
после вычисления `collateral_sym`/`debt_sym`, используется в двух местах, где раньше
код слепо доверял `get_pool_tvl()`:
1. LST cold-start UniV3-fallback (Camelot/Fluid пусты, `_univ3_tvl > 0`) — теперь
   дополнительно требует `_has_real_swap_route`, иначе как раньше падает в
   `swap_venue="shallow"`.
2. Основная non-LST ветка (`else:` блок) — если `_has_real_swap_route` ложно, TVL
   вообще не запрашивается (`get_pool_tvl()` для незнакомой пары возвращает
   $5M cold-start default, а не 0 — именно этот default и был риском), пара сразу
   помечается `pool_too_shallow=True`/`_max_partial_coll_usd=0.0`.
   `BACKRUN_ALT_SELL_FEE`-фоллбэк (независимо верифицированный альт-тир) после этого
   всё ещё может спасти пару — не тронут.

Не тронуто сознательно: `swap_venue in ("camelot", "fluid")` пути — Camelot/Fluid
capacity читается из отдельных живых кэшей (`get_camelot_*`/`get_fluid_*`), не из
`get_swap_path_info()`, гейт им не нужен и не применён (эти venue — Arbitrum-артефакт,
Camelot физически не на Base, ждут Phase 6/7 Aerodrome-интеграции, см. §6.1).

Проверено, что фикс реально закрывает риск, не только компилируется:
`decision_worker.py`/`position_breakdown_worker.py` уже проверяли
`result["pool_too_shallow"]`/`expected_profit_usd` **до** передачи в
`_select_route()`/исполнения — `select_best_route()` (`profit_router.py`) сам по себе
гейта не имеет (комментарий, утверждавший "guaranteed to have pool liquidity",
поправлен на честный), но фиктивный route до контракта дойти не может: и
`decision_worker`, и `position_breakdown_worker` отбрасывают позицию по
`pool_too_shallow`/profit-порогу раньше, чем calldata с фиктивным route был бы
использован. Живой sanity-check: `has_verified_swap_route('LBTC','USDC')` → `False`,
`has_verified_swap_route('WETH','USDC')` → `True`.

Тесты: 400 passed / 4 failed — тот же baseline (`test_morpho_discovery.py`×2,
`test_sniper_gates.py::TestHappyPath`×2), ноль регрессий.

---

## 6. PHASE 6 — Архитектурный редизайн execution/broadcast (research spike, самая рискованная сессия)

Это то, что в исходном fork-плане называлось "Phase 4" (отложено сознательно). Аудит
уточнил periметр — вот все файлы, чья логика **не просто содержит Arbitrum-константу, а
целиком построена на допущении, которого на Base нет**:

| Файл | Объём | Допущение, которое ломается на Base |
|---|---|---|
| `services/sequencer_feed.py` | 857 строк | Сырой бинарный `l2Msg` WSS-протокол ноды Arbitrum Nitro (`wss://arb1.arbitrum.io/feed`) — на Base такого протокола не существует |
| `services/gattaca_sender.py` | 165 строк | Отправка ставок в Kairos Express Lane relay — Base-аналога аукциона нет |
| `core/execution_paths.py` | 29 строк | `path_a`/`path_b` — деление на "до оракула, через Kairos EL" / "после оракула, гарантированный блок N+1" |
| `cache/pre_event_state.py` | — | State machine `PRE_EVENT_FIRE`, целиком построен на pre-confirmation сигнале от sequencer_feed |
| `workers/sniper_broadcast.py` | 1101 строк | Primary broadcast = Gattaca/Kairos, fallback = arb1-sequencer HTTP; explicit комментарий "WSS-пути убраны — в 10-300x медленнее Gattaca" |
| `workers/sniper_gates.py` | 2405 строк | Multi-operator одновременный Kairos-fire, headroom-логика на допущении "лишний gasPrice бесплатен" (Arbitrum Nitro-специфика) |
| `workers/sniper_loop.py` | — | Отдельный луп поддержания баланса Kairos-депозита |
| `workers/decision_worker.py` | — | Флаг `pay_kairos` протянут через ~8 точек сборки calldata |
| `workers/position_breakdown_worker.py` | — | Динамический профит-флор на основе `_kairos_bid` |
| `workers/attack_window_refresh_worker.py` | — | Тайминг-математика на блок-дельтах, откалиброванных под Arbitrum ~0.25s |
| `analysis/svr_bundle_detector.py` | 259 строк | ~~Детект OEV-бандлов методом "нет публичного мемпула → детектим постфактум по блокам" — на Base мемпул публичный, стратегия неверна~~ **ОПРОВЕРГНУТО 2026-08-11** — на Base мемпула тоже нет (см. `docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`), стратегия верна как есть, нужна только замена Arbitrum-адресов на Base (уже частично сделано Phase 5) + опционально Flashblocks как ускоритель того же детекта |
| `tg/bot.py` (частично) | из 2553 | `/sequencer`, `/timeboost` команды показывают Arbitrum-only концепты |
| `scripts/fund_compound_contract.py` | 103 строк | Существует только для пополнения Kairos-бюджета контракта |

Плюс **сквозная находка, не пойманная исходным grep** (агент нашёл дополнительно):
**Camelot DEX** — Arbitrum-нативная биржа без деплоя на Base, но `swap_venue="camelot"`
живой роутинг-опшн в `config.py`, нескольких `core/adapters/*`, `analysis/*`,
`workers/*`, и **на уровне Solidity** в `contracts/src/FlashLiquidator.sol` /
`FlashLiquidatorProtocol.sol`.

### 6.1 Важное разграничение: flash loan source vs swap venue — это НЕ одно и то же

**✅ Research-часть ЗАКРЫТА 2026-08-11** —
`docs/DEX_VENUE_RESEARCH_2026-08-11.md`. Реальные ончейн-данные по 13
whitelist-активам: Aerodrome **SlipStream** (не базовый ve(3,3)-AMM,
важное уточнение к пункту 1 ниже) держит в 5-∞ раз больше реальной
ликвидности, чем текущий Uniswap V3, по 7 из 13 активов — включая LBTC,
который сегодня **вообще не имеет рабочего маршрута** (нулевая реальная
Uniswap V3-ликвидность). Архитектурно SlipStream — форк Uniswap V3 с
сохранённым интерфейсом (включая callback'и), что делает интеграцию
дешевле, чем предполагал пункт 3 ниже — не "новый код роутинга", а второй
router/factory-адрес с переиспользуемым calldata-форматом. Рекомендация:
добавить SlipStream как второй swap-venue (не замену Uniswap V3), адреса
роутера/фабрики/квотера уже верифицированы в исследовании. Детали и полная
таблица приоритетов по активам — в самом документе.

**Flash loan уже решён и не требует research.** Источник flash loan — это Aave v3 Pool
(`AAVE_POOL_ADDRESS`), он уже подставлен и проверен on-chain в Phase 2
(`0xA238Dd80C259a72e81d7e4664a9801593F98d1c5`). Это не связано с Camelot вообще.

**Camelot в этой кодовой базе — это venue для СВОПА**, отдельный шаг в пайплайне
ликвидации:

```
flash loan (Aave)
  → repay debt
  → receive collateral
  → SWAP collateral → asset для возврата flash loan   ← ВОТ ЗДЕСЬ был Camelot
  → repay flash loan
  → profit
```

На Arbitrum движок пользовался Camelot как одним из swap-venue наравне с Uniswap V3
(вероятно, за более глубокую ликвидность по части пар или более низкую комиссию —
надо перепроверять по коду `dex_liquidity_model.py`/`profit_router.py`, не додумывать).
Camelot на Base не задеплоен — нужен Base-native эквивалент **именно для этого шага**,
не для flash loan.

**Решение по вопросу пользователя (2026-08-04, сессия 2):** это требует качественного
research, предположениями не заменить — экономика ликвидации напрямую зависит от
slippage/глубины ликвидности на своп-шаге, ошибка здесь тихо режет профит на каждой
ликвидации. Research-задача, часть Phase 6 (не отдельная угадайка):

1. ~~Составить список кандидатов на Base: Uniswap V3..., Aerodrome (крупнейший DEX на
   Base по TVL, veAMM+slipstream-модель, архитектурно ближе к Curve/Solidly, чем к
   Uniswap V2/V3 — swap-роутинг и Solidity-интеграция будут отличаться от того, что есть
   в контракте сейчас)~~ — **уточнено 2026-08-11**: Aerodrome — это ДВА разных продукта,
   ve(3,3)-AMM (Curve/Solidly-подобный, почти не участвует в ликвидности наших пар) и
   **SlipStream** (форк Uniswap V3, именно там реальная глубина) — см. итог §6.1 выше.
   PancakeSwap V3 (тоже форк Uniswap V3) всплыл как значимый третий источник для
   SOL/cbXRP, не входил в исходный список кандидатов.
2. ✅ Реальный замер глубины ликвидности по конкретным whitelist-парам сделан —
   `docs/DEX_VENUE_RESEARCH_2026-08-11.md`, полная таблица по 13 активам.
3. ~~Оценить стоимость и сложность Solidity-интеграции роутера каждого кандидата (у
   Aerodrome другой интерфейс роутинга... не просто смена адреса константы, а новый код
   в контракте)~~ — **опровергнуто/уточнено 2026-08-11**: для SlipStream конкретно это
   почти "смена адреса константы" — интерфейс идентичен Uniswap V3 (включая callback'и),
   `analysis/calldata_encoder.py`'s UniV3 path-encoding helper переиспользуется. Дешевле,
   чем была интеграция Camelot (другой, Algebra-интерфейс).
4. ✅ Результат задокументирован — `docs/DEX_VENUE_RESEARCH_2026-08-11.md`, конфиг/
   Solidity пока не тронуты (research-сессия), готово к использованию в
   implementation-сессии.

### 6.2 Execution/broadcast: полный редизайн, но на основе наработанной практики v3

**Решение по вопросу пользователя (2026-08-04, сессия 2):** делаем полный редизайн под
Base, не временную заглушку — но осознанно переносим наработанные на Arbitrum принципы
(latency-дисциплина, точность гейтов, детект конкурентов), проверяя каждый на
применимость к Base, а не копируя вслепую. Ниже — что конкретно переносится **по духу**,
что переносится **почти как есть**, и что явно **не переносится** (или даже может быть
переупрощено — сам факт, что Arbitrum-практики сложные, не значит что они идеальны).

**Ключевой контекст, меняющий калибровку "насколько агрессивным быть":** précheck
([[project-base-precheck-2026-08-03]]) показал OEV-захват на Base кардинально другой,
чем на Arbitrum — Aave 8.6%, Morpho 0.1%, Compound 4.9% захвачено конкурентами, против
~96%-доминирования одного бота (Atlas) на Arbitrum. Часть Arbitrum-сложности
(Timeboost-аукцион ставок, `path_a` — огонь ДО подтверждения оракула, sub-block
latency-гонка) была прямым ответом на конкуренцию с почти-монополистом. На Base пока
такой конкуренции нет — значит часть этой сложности может оказаться overengineering
для текущей стадии рынка, а не обязательным стандартом. Это ровно то, о чём была
формулировка "возможно, они не идеальны и есть что оптимизировать" — стоит держать в
уме именно этот угол при редизайне, не только "как перенести", но и "точно ли нужно
переносить всё как есть".

**Переносится по духу, требует Base-специфичного передизайна механики:**
- Kill switch: различение tech-revert / race-revert / not_liquidatable перед
  soft-pause — принцип верный вне зависимости от чейна
  ([[project-contested-market-audit-2026-07-19]]), но пороги (50 consecutive×2,
  daily loss>$500) откалиброваны под Arbitrum-частоту попыток — на Base с другим block
  time и другой конкуренцией эти числа нужно выводить заново из реальных данных, не
  копировать.
- Attack window pre-fire (HF ≤ 1.02 → готовность к раннему исполнению) — сама идея
  watchlist-based pre-filtering универсальна, но агрессивность/тайминг "насколько рано
  стрелять" была откалибрована под гонку с Atlas; на Base с низким OEV-захватом,
  возможно, не нужен настолько ранний/рискованный fire — meньше risk of
  negative-inclusion revert может оказаться выгоднее, чем на Arbitrum.
- Broadcast-редундантность — принцип "нет единой точки отказа в hot path" транслируется
  напрямую (было: dual WSS sequencer feed + multi-path broadcast до 7 путей через
  Alchemy/QuickNode/Kairos), но механика меняется полностью: на Base это будет
  диверсификация по RPC-провайдерам из уже вычищенного 7-провайдерного пула (Phase 2),
  не Kairos/Gattaca multi-path.

**Переносится почти как есть (инженерная дисциплина, chain-agnostic):**
- "Не глотать ошибки молча" — `except: continue` без разбора убивал pipeline на 78%
  stale в одном случае ([[feedback-breakdown-silent-skip-fix]]) — это урок про Python/
  инженерную гигиену, не про Arbitrum, переносится без изменений.
- Подтверждать состояние по on-chain событию, а не по кэшу, перед действием (урок
  из Gate 12b poisoning — [[feedback-gate12b-poisoning-inclusion-race]]) — универсальный
  принцип корректности, не завязан на sequencer-механику.
- `path_b`-паттерн ("дождаться подтверждённого receipt, потом стрелять с гарантией
  block N+1") — по сути просто "медленный надёжный путь через обычный RPC", в нём нет
  ничего Arbitrum-специфичного, кроме имени и таймингов; хороший кандидат остаться
  почти без изменений как baseline-путь, вокруг которого дальше проектируется
  Base-версия быстрого пути.
- Sentinel/aggregate discipline в аналитике (не мешать sentinel-флаги типа `-999999`
  с реальными деньгами при SUM — [[feedback-profit-sentinel-in-analytics]]) —
  универсальный урок про аналитику, переносится как есть.

**Не переносится / вероятно упрощается, а не переизобретается 1-в-1:**
- Timeboost-аукцион ставок (Kairos/Gattaca) целиком — эквивалента на Base нет,
  удаляется, не адаптируется.

**Переносится почти как есть (пересмотрено 2026-08-11, см. ниже):**
- `analysis/svr_bundle_detector.py` — ~~стратегия "нет публичного мемпула → детектим
  бандлы постфактум по блокам" неверна на Base (мемпул публичный) — не патч, а другая
  стратегия детекта (смотреть мемпул напрямую)~~ **ОПРОВЕРГНУТО**: гипотеза "на Base
  публичный мемпул" перепроверена и не подтвердилась — OP Stack (Bedrock, 2022) сознательно
  убрал P2P-гошип pending-транзакций именно ради анти-MEV, у Base приватный
  sequencer-only мемпул, как и у Arbitrum. `newPendingTransactions` у Alchemy/QuickNode на
  Base — не глобальная видимость, а только то, что прошло через самого этого провайдера
  (задокументированная оговорка Alchemy, на L1 несущественная из-за P2P-гошипа, на Base
  критичная из-за его отсутствия). Стратегия детекта "постфактум по блокам" остаётся
  корректной на Base по той же причине, что и на Arbitrum — нужна только замена адресов
  (Phase 5), не редизайн стратегии. Полный разбор —
  `docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`.
- Возможно, вся многоступенчатость `path_a`/pre-event-fire-до-оракула не нужна на
  старте — если конкуренция на Base низкая (0.1-8.6% захвата), может быть оправдан
  более простой единый execution path с хорошим `path_b`-baseline и добавлением
  сложности только когда реальные данные покажут, что она нужна (тот же принцип, что
  уже использовался при решении не резать адаптеры Aave/Compound "заранее" — сначала
  простое рабочее решение, усложнение по факту наблюдаемой конкуренции).

### Как подходить к этой сессии

**Не начинать с кода.** Сначала — research-спринт (как было и на Arbitrum: сначала
измерили OEV-захват Atlas, потом строили под него):
1. ✅ **ЗАКРЫТО 2026-08-11** — `docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md`. Разобрались,
   что Base реально предлагает вместо Timeboost: flashblocks (~200ms pre-confirmation
   blocks, сигнал раннего обнаружения, НЕ аукцион приоритета), публичного builder/bundle
   API нет (единый централизованный sequencer, Coinbase), аналог OEV-relay — тот же
   Atlas/Chainlink SVR, что на Arbitrum (précheck уже измерил слабый захват —
   [[project-base-precheck-2026-08-03]]). Вывод: Kairos/Gattaca-биддинг переносить
   некуда — план и так помечал это "не переносится" (§6.2), теперь подтверждено фактом
   инфраструктуры, не только по аналогии.
2. ✅ **ЗАКРЫТО 2026-08-11** — `docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`. Гипотеза
   "на Base публичный мемпул" (упомянутая в исходном аудите как факт) **проверена и
   опровергнута** — OP Stack сознательно не гошипит pending-tx P2P (анти-MEV решение с
   Bedrock 2022), у Base приватный sequencer-only мемпул, как и у Arbitrum;
   `newPendingTransactions` у RPC-провайдеров показывает только их собственный локальный
   ingest, не сеть. Вывод: `svr_bundle_detector.py` НЕ нужно переписывать под
   "mempool-watching" — стратегия "постфактум по блокам" остаётся верной, требуется
   только замена адресов (Phase 5) + опциональное ускорение через Flashblocks
   (research (a)).
3. ✅ **ЗАКРЫТО 2026-08-11** — `docs/DEX_VENUE_RESEARCH_2026-08-11.md`. Swap-venue
   research (см. 6.1) завершён: Aerodrome SlipStream — рекомендованный второй
   swap-venue, реальные цифры ликвидности по 13 whitelist-активам, адреса
   Router/Factory/Quoter верифицированы, интеграционная стоимость ниже, чем считалось
   изначально (тот же Uniswap V3 интерфейс).
4. Все три research-ветки (1-3) закрыты — можно приступать к implementation-сессии:
   спроектировать Base execution/broadcast архитектуру заново (полный редизайн, см. 6.2),
   сознательно решая для каждого элемента Arbitrum-практики: переносим по духу /
   переносим как есть / не переносим и почему.

**Статус рекомендации:** research-спринт (пункты 1-3) полностью закрыт 2026-08-11 —
все три ветки независимо завершены в один день, разными сессиями. Следующий шаг —
implementation-сессия Phase 6 (пункт 4), опирающаяся на все три research-документа.

### 6.3 Phase 6 implementation, подсессия 1/2 — cleanup + simplify ✅ ЗАКРЫТА (2026-08-11)

Пользователь выбрал делать implementation не одним махом, а подсессиями (тот же паттерн,
что все предыдущие Phase): подсессия 1 = удалить мёртвый Kairos/Gattaca-код + свести
execution-path к единственному baseline (path_b) + Base-таймингом добить файл, явно
пропущенный Phase 5. Подсессия 2 (Flashblocks WS-детект, новый код) — отдельная сессия.

**Ключевая находка при разведке, снизившая риск сессии:** в форкнутом `config.py` уже
стояли `PRE_EVENT_FIRE_FAST_LANE = False` (отключено ещё 2026-06-10 на Arbitrum — A/B
0/15 vs 3/3 reactive) и `EXECUTION_PATHS_SIMPLIFIED = True` — значит ветки
`PRE_EVENT_FIRE_AIO`/`PRE_EVENT_FIRE_CORR` в `sniper_gates.py` уже были недостижимы в
рантайме. Единственный реально достижимый Kairos-код — блок "Phase 0 multi-operator
simultaneous Kairos fire" (`sniper_gates.py`), взводимый и через `path_w` (SVR
apply-window fire, живой механизм) — его и вырезали. `path_a`/`path_b`-константы в
`core/execution_paths.py` и `cache/pre_event_state.py` НЕ удалены — оставлены как inert
scaffolding с поправленными комментариями, полноценный редизайн (нужен ли pre-event путь
на Base и на основе какого сигнала, вероятный кандидат — Flashblocks) — подсессия 2.

**Сделано:**
- `services/gattaca_sender.py` удалён целиком.
- `workers/sniper_broadcast.py`: убраны `_kairos_bid_usd()`/`_send_gattaca_aio()`/
  `include_gattaca`-параметр везде; `_BROADCAST_URLS` расширен с 2 адресов
  (RPC_EXEC_PRIMARY-или-RPC_NATIVE + Alchemy) до полного 7-провайдерного бесплатного
  Base-пула (Phase 2/5.3) — на Base нет единого низколатентного "primary" вроде
  arb1-sequencer, redundancy = широкий параллельный race.
- `workers/sniper_loop.py`: убран Kairos-баланс-чек и warmup-вызов удалённого модуля;
  переименован misleading `_w3_kairos`→`_w3_maint` (использовался и для generic gas-price
  polling).
- `workers/decision_worker.py` (3 места) / `workers/position_breakdown_worker.py`:
  Kairos-bid floor → плоский `max($0.5, profit×10%)`, `pay_kairos=False` литералом (kwarg
  остаётся — ABI контракта его ждёт до Phase 7).
- `workers/sniper_gates.py`: удалён multi-operator Kairos fire блок; headroom-комментарий
  поправлен под Phase 5 §5.3b находку (overpay НЕ бесплатен на Base).
- `analysis/svr_bundle_detector.py`: найден и починен реальный баг — захардкоженный
  `AAVE_POOL_ADDRESS` не совпадал с проверенным `config.AAVE_POOL_ADDRESS` (Phase 2);
  теперь импортируется из config.
- `workers/attack_window_refresh_worker.py` — файл, явно пропущенный Phase 5: block-time
  константы (`_b_delta`, `_SAME_ASSET_SEED_SEC` 1.5→12.0, `_SAME_ASSET_SEED_FAST_SEC`
  0.3→2.4, `_SAME_ASSET_HF_STALE_SEC` 2.0→16.0, `_SAME_ASSET_HF_STALE_FAST` 0.25→2.0)
  пересчитаны тем же методом Phase 5 §5.2 (N блоков × новое время блока, far/hot-тиры
  сохраняют исходное соотношение). **Побочная находка:** `_PRIMARY_URL = config.RPC_LAVA`
  — пустой на Base ("unverified", дефолт `""`), каждый цикл молча фейлился и падал на
  fallback; заменён на провалидированный `RPC_ANKR`.
- `tg/bot.py` / `tg/notifier.py`: `/timeboost` команда удалена (была статичной заглушкой);
  `/sequencer` больше не крашится — `analysis/gas_auction_engine.py` **не существует в
  дереве вообще** (не только `normal_ms`-константа, как предполагал план), импорт
  обёрнут в try/except с graceful-деградацией. Попутно найдены и починены **две
  сломанные ссылки на `arbiscan.io`** (Arbitrum explorer) в TX-ссылках — заменены на
  `basescan.org`. `_cmd_profit` — убран Kairos-cost блок, который вызывал
  несуществующий `db.get_kairos_fire_counts()` (молча гасился try/except).
- `config.py`: GATTACA_*/KAIROS_* inert-плейсхолдер блок (§L82-96 в исходном плане)
  удалён — комментарий сам говорил "Phase 4 (deferred)", это и есть та отложенная сессия.
- Мелкие comment-only правки (Arbitrum→Base, устаревшие Timeboost/Kairos упоминания) в
  `core/adapters/base.py`/`morpho_adapter.py`/`compound_adapter.py`,
  `cache/presigned_tx_cache.py`, `workers/compound_gate.py`.
- `tests/test_sniper_broadcast.py::test_gattaca_not_queued_for_pre_event` удалён (тестировал
  retired-поведение).

**Тесты:** 377 passed / 4 failed (baseline 378/4 минус 1 намеренно удалённый тест) —
**тот же 4 pre-existing failures**, что и в предыдущих сессиях
(`test_morpho_discovery.py`×2, `test_sniper_gates.py::TestHappyPath`×2), ноль новых
регрессий. Прогнано с реально поднятым локальным Postgres (был выключен в начале сессии —
без него 8 доп. ERROR + 1 FAIL от connection refused, не от кода).

**Осознанно НЕ сделано в этой сессии** (не входило в план, найдено попутно, стоит
перепроверить отдельно): `services/rpc_cold_pool.py` docstring целиком описывает
Arbitrum-эры провайдерный ростер (arb1/Lava-первый/Chainstack-WSS) — не актуализирован
под Base-пул; `services/receipt_collector.py:968` и `cache/pre_event_state.py:30` — чисто
исторические комментарии про инциденты на Arbitrum, оставлены как есть (не искажают
текущее поведение).

**Критерий готовности:** `grep -rniE "kairos|gattaca|timeboost" --include="*.py"
--exclude-dir=venv .` — только исторический/объясняющий текст, ноль исполняемого кода;
`grep -rn "GATTACA_\|KAIROS_"` — ноль везде кроме комментариев. Both confirmed 2026-08-11.

**Следующий шаг:** подсессия 2/2 (Flashblocks WS-клиент — новый код, детект-сигнал взамен
Kairos-канала), затем Phase 7 (контракт, Aerodrome Solidity-интеграция).

### 6.3-R Ревью подсессии 1/2 и правки по его итогам ✅ (2026-08-11, тот же день)

Отдельной сессией проведено полное ревью коммита `3b5f07f0`. **Основа подтверждена:**
ноль исполняемого Kairos/Gattaca-кода, `pay_kairos` корректно остался только как
ABI-kwarg, `path_w` не задет, `import main` + 9 воркеров чисты, 377/4 воспроизведены
ровно (те же 4 pre-existing). Но три из четырёх «попутных багов», заявленных как
починенные, оказались починены неполностью, и один пересчёт таймингов внёс регрессию.

**P0-1. `_PRIMARY_URL` в `attack_window_refresh_worker.py`: мёртвый эндпоинт заменили
на другой мёртвый.** Правка `RPC_LAVA`(пустой)→`RPC_ANKR` воспроизвела ровно тот же
баг: живая проба показала, что `rpc.ankr.com/base` отвечает `-32000 Unauthorized:
You must authenticate your request with an API key` и на read, и на write. Три файла
репозитория уже несли пометку «Ankr — API key disabled 2026-06-23»
(`services/rpc_cold_pool.py`, `services/rpc_protocol_pool.py`,
`workers/position_breakdown_worker.py`) — их не сверили. Формулировка «Phase 2/5.3-vetted»
тоже неточна: Phase 2 писала, что précheck провайдеров *просмотрел*, а не проверил
живьём. → `_PRIMARY_URL = config.RPC_PUBLICNODE` (проверен живьём на обоих методах).

**P0-2. Пересчёт `_SAME_ASSET_SEED_SEC` 1.5→12.0 сломал predictive-arm.** Блок-скейл
применили к сну луп'а, тогда как `PREDICTIVE_ARM_IMMINENT_SEC = 4.0` остался
wall-clock. Флаг imminent виден seed-loop'у только на его следующем пробуждении →
при сне 12с > окна 4с кросс проходит целиком между двумя пробуждениями, hot-каданс
не включается, и весь механизм Lever-1+Lever-2 (ради которого этот луп существует)
обесценивается. До правки: 1.5с < 4с → 2-3 пробуждения внутри окна. Корень ошибки —
каданс и RPC-нагрузка это РАЗНЫЕ ручки: пробуждение = дешёвый in-memory скан
watchlist, а RPC выпускает только stale-гейт. Блок-скейл принадлежит гейту, не сну.
→ `_SAME_ASSET_SEED_SEC` 12.0→4.0 (2 блока), `_SEED_FAST_SEC` 2.4→2.0 (ровно 1 блок),
пороги `HF_STALE` 16.0/2.0 оставлены как есть (это и есть RPC-губернатор),
`PREDICTIVE_ARM_IMMINENT_SEC` 4.0→12.0 (6 блоков) + инвариант
`_SAME_ASSET_SEED_SEC < PREDICTIVE_ARM_IMMINENT_SEC` зафиксирован в `config.py`.

**P0-3. `/sequencer` продолжал падать.** Обёрнут был второй импорт
(`gas_auction_engine`), а первый — нет: `analysis/sequencer_queue_estimator.py` это
12-строчная заглушка, в которой `get_block_stats` никогда не было
(есть `record_block`/`get_queue_estimate`/`get_stats`). Команда роняла ImportError на
первой же строке, polling-цикл его глотал, пользователь не получал ничего.
→ оба импорта опциональны; `normal_ms` дефолт 250 (Arbitrum) → 2000 (Base).

**P1-4. Broadcast-пул не провалидирован.** Живые пробы всех шести URL
(`eth_blockNumber` + `eth_sendRawTransaction`, 2026-08-11): `mainnet.base.org`,
`base.drpc.org`, `base-rpc.publicnode.com`, `1rpc.io/base` — ✅ оба метода;
`base.llamarpc.com` — ❌ Cloudflare 521 (в т.ч. с браузерным User-Agent);
`rpc.ankr.com/base` — ❌ 401. То есть «7-провайдерный race» фактически
4-провайдерный. **Решение пользователя: состав пула не трогать здесь** — полноценная
RPC-карта (много провайдеров, правильно распределённых по ВСЕМ путям движка, как в
Arbitrum-сборке) делается отдельной сессией, см. §6.4. Результаты проб зафиксированы
комментарием в `workers/sniper_broadcast.py`, чтобы не выглядели забытой грязью.

**P1-5.** `config.py` у `WSS_SEQUENCER_FEED` всё ещё утверждал «Base/OP Stack has a
visible mempool» — прямо опровергнуто research (b) в тот же день — и ссылался на
«Phase 4 (deferred)», закрытую этой же сессией. Заменено на явную пометку-опровержение
со ссылкой на `PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md`.

**P1-6.** Коммит объявил `attack_window_refresh_worker.py` «закрытым по Base-таймингу»,
пересчитав 5 констант из ~20; остальные не рассматривались. Проведён поимённый разбор
ВСЕХ временных констант модуля и записан таблицей в сам файл (критерий: ×8 только для
«сколько блоков подождать»; сетевые таймауты, RPC-квоты, ритм Chainlink и человеческие
таймауты — chain-agnostic). Итог: block-derived только группа SAME_ASSET + `_b_delta`,
т.е. пересчитанное было пересчитано верно, но это не было доказано. Попутно помечено:
`sniper_state.LIQ_PRICE_MAX_AGE_SEC = 120.0` (Gate 9) под Base ещё не пересматривался.

**P1-7.** Второй gas-headroom комментарий (`sniper_gates.py`, batch-путь) не получил
Base-предупреждения «overpay НЕ бесплатен» — дописан.

**P2.** `fire_presigned_multi_aio()` + `presigned_tx_cache.get_all_presigned()` удалены
(мёртвый код без вызовов; без Express Lane одновременная отправка с 5 EOA не даёт
ordering-преимущества на FIFO-секвенсоре). `decision_worker._try_presign` продолжает
писать per-operator записи — оставлено осознанно (при `OPERATOR_KEYS=[]` подписывает
ровно один аккаунт, ноль стоимости), с явным указанием в докстринге кэша, какое решение
обязана принять сессия провижининга операторов. Лейблы путей в `tg/bot.py`: добавлены
отсутствовавшие `path_w`/`path_s` (на Base это ЖИВЫЕ пути, печатались сырым слагом),
`path_a` помечен retired.

**Тесты после правок:** 377 passed / 4 failed — тот же baseline, ноль регрессий.

### 6.3-B Phase 6 implementation, подсессия 2/2 — preconf-фид Base ✅ ЗАКРЫТА (2026-08-11)

**Главная поправка к плану: «Flashblocks WS-клиент» построить нельзя — бесплатного WS
не существует.** Живые пробы 2026-08-11: `wss://mainnet-preconf.base.org` отдаёт HTTP 405
на upgrade (и mainnet, и sepolia), dRPC на `eth_subscribe(["newFlashblocks"])` отвечает
`Unsupported subscription (code 23)`, WS у publicnode молчит. Доки Base это подтверждают
прямым текстом: «public Base endpoints are HTTP only… use a node provider for WebSocket».
Плейсхолдер под будущий keyed-провайдер сознательно НЕ заведён (то же правило, по которому
подсессия 1 удалила инертный KAIROS_*/GATTACA_* блок).

**Что работает вместо него (проверено живьём):** тот же хост по HTTP отдаёт JSON-RPC, где
тег `pending` = состояние текущего flashblock'а. `eth_getBlockByNumber("pending")` растёт
внутри блока (56→102→168 tx), `eth_getLogs{fromBlock:"pending",toBlock:"pending"}` возвращает
логи недозапечатанного блока с фильтрами по адресам/топикам. Нужен браузерный User-Agent
(Cloudflare иначе 403 — [[feedback-web3py-hex-and-cloudflare-gotchas]]).

**Замер выигрыша (25 мин, 8 раундов оракула WETH/USD и BTC/USD, 8 из 8 без промахов):**
лог `AnswerUpdated` виден в preconf-виде на **1.69–2.91 с раньше** (среднее ≈2.05 с), чем в
запечатанном блоке — то есть почти целый блок Base форы. Ноль случаев «увидели в pending,
а в блок не попало» на этой выборке.

**Сделано:**
- `services/flashblocks_feed.py` (новый) — preconf-фид: один фильтрованный `getLogs` по
  `pending` за полл (агрегаторы + Aave Pool + Morpho Blue + оба Comet-рынка, union топиков).
  Каданс armed/idle: 200ms (=1 flashblock) когда есть presign или наш tx в полёте, иначе 1s.
  Три сигнала: (а) `AnswerUpdated` → `set_oracle_pending` + `set_oracle_pending_price` +
  keeper-hash + `notify_oracle_event` (взводит fast lane); (б) чужие ликвидации
  (`LiquidationCall`/`Liquidate`/`AbsorbCollateral`) → адрес заёмщика + TTL-карта
  `is_preconf_liquidated()`; (в) наш собственный tx в preconf-блоке → ранний inclusion-замер.
  **Preconf никогда не подтверждает** — только взводит; авторитет остаётся за
  запечатанным блоком/receipt'ом ([[feedback-gate12b-poisoning-inclusion-race]]).
  Сигнал (б) намеренно НЕ подключён к гейтам: выпавший хвостовой flashblock заставил бы
  пропустить живую позицию, сначала нужны боевые данные о его надёжности.
- `services/sequencer_feed.py` (857 строк арбитрумного бинарного протокола) **удалён**;
  `sequencer_feed_loop()` из `sniper_oracle.py` и его планирование в `sniper_loop.py`
  убраны; `main.py` вместо двух мёртвых feed-воркеров запускает один `flashblocks_feed`
  (под супервизором). Реестр наших tx и feed-статистика переехали в новый модуль.
- `workers/price_worker.py`: удалены `_discover_ocr_forwarders()` + `_discover_config_digests()`
  (~150 строк, 200k-блочный скан на старте и поток обновления раз в 30 мин). Существовали
  ровно для одного потребителя — арбитрумного декодера calldata. На Base агрегатор сам
  публикует цену и roundId, гадать не по чему.

**Найдено и починено по дороге — два бага, из-за которых лог-детект оракула на Base был
слеп:**

**P0-A. Фильтр по адресам прокси вместо агрегаторов.** `AnswerUpdated` эмитит агрегатор, а
не `EACAggregatorProxy` из `config.CHAINLINK_FEEDS`. Замер на окне в 1000 блоков: фильтр по
прокси — **0 логов**, по разрешённым агрегаторам — 4. `oracle_logs_loop` (async, 250ms,
«hot path подтверждения») использовал прокси с комментарием «некоторые RPC индексируют и по
прокси» — не индексируют; луп никогда не подтвердил ни одного раунда, всю работу тянул
только `oracle_tx_worker`, который резолвит агрегаторы правильно. Заведён
`services/chainlink_aggregators.py` — единый резолвер, которым теперь пользуются все три
потребителя.

**P0-B. `toBlock = head − 4` = 8 секунд слепоты.** Константа калибровалась под CDN arb1,
который стримил soft-блоки на 3-4 вперёд (~1с на Arbitrum). На Base CDN нет, блок 2с —
та же константа означала подтверждение раунда на 4 блока позже, чем возможно. Заменено на
`toBlock = head` плюс перекрытие в 2 блока при следующем полле (реплика, не успевшая
проиндексировать голову, теперь стоит латентности, а не потерянного раунда); дедуп по
`(symbol, round_id)` делает перескан бесплатным. Правка в обоих сканерах —
`sniper_oracle.oracle_logs_loop` и `oracle_tx_worker`.

**Структурная находка Base (не баг, ограничение чейна):** из 12 фидов whitelist'а
`AnswerUpdated` эмитят только **3** — WETH, tBTC (=BTC/USD) и AAVE. Остальные (cbETH,
wstETH, weETH, wrsETH, EURC, LBTC, и вероятно ezETH/syrupUSDC) — Aave capped/composite
адаптеры, у них нет `aggregator()` и они не эмитят событий вообще. Для LST это частично
закрыто композитным путём (ratio × WETH, а WETH-раунд событие даёт), для EURC/LBTC —
дыра в лог-детекте. Резолвер отделяет «структурно нет источника» от «RPC не ответил»
(первый живой прогон ошибочно записал 5 здоровых фидов в адаптеры из-за 429/521) и
показывает обе группы в `/sequencer`. Поиск реального сигнала обновления для
адаптер-фидов — отдельная задача, гадать по ABI адаптера здесь не стали.

**Тесты:** 395 passed / 4 failed — те же 4 pre-existing (`test_morpho_discovery.py`×2,
`test_sniper_gates.py::TestHappyPath`×2), ноль регрессий; +18 новых тестов
(`tests/test_flashblocks_feed.py`), дедуп-тест перенесён с удалённого модуля. Плюс живой
smoke-прогон самого воркера: 24 полла, ноль ошибок, оба каданса, чистое завершение по
KILL_EVENT.

**Осознанно не сделано:** WS-транспорт (нет доступа — см. выше); подключение
preconf-сигнала о конкурентах к гейтам; `ORACLE_TX_SCAN_SEC=0.25` не трогали (на 2с блоках
это 8 поллов на блок, но константа общая для двух воркеров — калибровать отдельно, с
замером); `sniper_state.LIQ_PRICE_MAX_AGE_SEC` под Base по-прежнему не пересмотрен (хвост
из §6.3-R P1-6).

---

## 6.4 PHASE 6.5 — RPC-карта Base ⚠️ ЗНАЧИТЕЛЬНО ПРОДВИНУТА (2026-08-11), не закрыта

**Сделано:** полный живой прогон `scripts/rpc_stress_test.py` (сначала починен —
он тащил Arbitrum-адреса Aave DataProvider и Chainlink-**proxy** вместо
aggregator'а, оба бага дали бы ложные данные) против расширенного списка
Base-кандидатов. Результат и полная таблица — новый документ
`docs/RPC_MAP_BASE.md`. Кратко:
- `RPC_WARM` (был мёртвый llamarpc) → Lava; `RPC_LAVA`/`RPC_TENDERLY` заполнены
  реальными живыми URL (были пусты — "unverified on Base" от форка); `WS_ORACLE`
  (был полностью пуст — push-подписки на оракул не было вообще) → Alchemy WSS,
  `WS_ORACLE_FALLBACK` → dRPC WSS (бесплатный).
- Три пула (`rpc_cold_pool.py`/`rpc_protocol_pool.py`/`rpc_logs_pool.py`)
  переписаны под живые результаты, misleading `"arb1"`-имя убрано везде.
- `_BROADCAST_URLS` (`sniper_broadcast.py`) — с 4 до 7 живых free-провайдеров,
  каждый перепроверен именно на `eth_sendRawTransaction` (не только
  `eth_blockNumber`) заведомо невалидной tx; Lava читает отлично, но флапает на
  write — сознательно исключена из broadcast, оставлена в cold/protocol/logs.
- Alchemy (единственный платный, по решению пользователя) заведён под ровно
  три роли: `RPC_RECEIPT` (own-tx поллинг, та же роль что на Arbitrum после
  06-05), `WS_ORACLE`, `RPC_FLASHBLOCKS_PRECONF_WS`. Ключ — из
  `le-base/research/census/rpc_pool.py` (précheck), живёт только в `.env`
  (gitignored), не захардкожен в `config.py` (урок Phase 4 §4,
  `migrate_eth.py`).
- **Находка:** Alchemy `newFlashblocks` WS реально работает (~200ms каданс,
  подтверждено живьём), но отдаёт блокоподобный объект с `transactions[]`, не
  логи — не может заменить `eth_getLogs(pending)`-поллинг в
  `flashblocks_feed.py` без ABI-декодинга calldata по каждому протоколу.
  Использован **только** под свою форму: push-сигнал "наша tx уже в
  preconf-блоке" (`_flashblocks_ws_loop`/`flashblocks_ws_worker`, доп. к
  существующему HTTP-поллу, гейтится на пустой-по-умолчанию
  `RPC_FLASHBLOCKS_PRECONF_WS`). Полный разбор — `docs/RPC_MAP_BASE.md` §4.
- Тесты: 400 passed / 4 failed (тот же baseline + 5 новых тестов WS-комплемента).

**Продолжение той же сессии (2026-08-12) — пользователь спросил, собирались ли
ключи уже из `liquidation_engine_v3/.env` (Arbitrum).** Не собирались в первом
проходе — 7 из 9 проверенных оказались account-level, не chain-scoped: тот же
ключ, просто `/base/` вместо `/arbitrum/` в URL, работает без новой
регистрации (Ankr, dRPC-key, AllThatNode, Infura, Dwellir×2, Tatum — все
подтверждены `eth_chainId=0x2105` + полной батареей latency/getLogs/multicall/
write). Nodereal — тот же URL-паттерн живой, но конкретный ключ упёрся в
месячную квоту. Chainstack/QuickNode/GetBlock — НЕ account-level (per-chain
deployment/endpoint), нужен новый ресурс в том же дашборде, не сделано.
Результат первой волны: cold/protocol пулы 8→14, logs pool 5→9, broadcast
7→14 (добавлен `_EXTRA_HEADERS` в `sniper_broadcast.py` — только Tatum нужен
нестандартный `x-api-key` заголовок вместо URL-ключа).

**Вторая волна (тот же день, 2026-08-12) — пользователь провизионировал
Chainstack (новый узел) и GetBlock (новый токен) в своих дашбордах, проверил
QuickNode сам (free tier только 1-мес. триал — пропущен по решению), попросил
добавить Nodereal обратно несмотря на квоту.** Chainstack: p50 **172ms** (один
из самых быстрых во всём пуле), MC×100✓, write✓, WSS тоже живой — но getLogs
заблокирован на этом плане ("Archive, Debug and Trace requests are not
available"), поэтому в cold/protocol/broadcast, не в logs pool. GetBlock: ключ
верный, но аккаунт **сейчас без CU** (402) — не подключён. Nodereal — добавлен
per решению пользователя, пулы сами обрабатывают постоянно падающего
провайдера (cooldown+ротация).

**Третья волна (тот же день) — GetBlock (новый токен, первый упёрся в CU), Zan
(HTTP+WSS), BlockPI (keyed).** Все подтверждены полной батареей: GetBlock p50
~480-490ms, Zan p50 ~1.0-1.1s (медленно), BlockPI p50 ~380-410ms и явно
заявленный сервером потолок getLogs 5000 блоков (единственный провайдер с
точным числом в ошибке). Попытка keyed Thirdweb — 401, пользователь прислал
буквальный `${THIRDWEB_API_KEY}` вместо реального ключа, не подтверждено.

**Четвёртая волна (тот же день) — Thirdweb keyed, на этот раз с настоящим
client ID** (пользователь прислал client ID + secret key; URL нужен только
client ID, по примеру из документации thirdweb). Подтверждено: p50 350-364ms
(быстрее no-key Thirdweb — 423-527ms), тот же потолок getLogs 1000 блоков.
Добавлен как отдельный провайдер `Thirdweb-key` (отдельный rate-limit bucket,
не замена no-key варианта) во все четыре пула.

**Итог всех четырёх волн:** cold/protocol пулы 8→**20**, logs pool 5→**14**,
broadcast 7→**20**. Тесты: 400/4, без регрессий. Полная таблица —
`docs/RPC_MAP_BASE.md` §1.5-1.7.

**Пятая волна (2026-08-12, тот же день) — ревалидация из реального us-east-1.**
Временный `t3.micro` в `us-east-1c` (default VPC, снесён сразу после теста) —
`--http-only` прогон `scripts/rpc_stress_test.py` без платных ключей (все
протестированные провайдеры — публичные URL, захардкожены в скрипте). Полная
таблица и разбор — `docs/RPC_MAP_BASE.md` §2.5. Главная находка: **порядок не
переносится с dev-машины 1:1**. `base.org` (36ms) подтверждён как обоснованный
PRIMARY и по скорости, не только по no-quota/freshness. Но **Lava — топ-2 на
dev-машине (158-184ms) и текущий PRIMARY в `rpc_protocol_pool.py` — из Virginia
262-544ms, в разы хуже base.org/Tenderly/publicnode/blastapi/dRPC**; ранг dRPC
тоже падает (был топ-2, стал 5-м). Причина — выигрыш от размещения в
`us-east-1` идёт через близость к Cloudflare edge-PoP (Ashburn), не через
физическую близость к бэкенду RPC-провайдера (у Base, в отличие от Arbitrum,
нет AWS-IP-обхода Cloudflare — см. `SEQUENCER_LOCATION_BASE_2026-08-04.md`
§1.1), и это provider-specific, а не общий множитель. **Применение нового
порядка в коде пулов не сделано в этой сессии** — отдельное решение
пользователя (какие пулы переприоритезировать и на основе каких чисел, учитывая
Tenderly rate-limit на ×20 concurrent и общий вопрос per-pool throttle из §1.8).

**Шестая волна (тот же день) — переприоритизация пулов + простая
диверсификация, решение пользователя.** Применены числа из пятой волны:
`rpc_protocol_pool.py` PRIMARY Lava→publicnode (27ms confirmed, не PRIMARY
нигде ещё), `rpc_cold_pool.py`/`sniper_oracle._ORACLE_LOGS_URL_POOL`/
`position_breakdown_worker._WARM_POOL_URLS`/`_direct_rpc_candidates` —
Lava демотирована везде, blastapi (43ms confirmed, был недооценён на dev как
268-321ms) добавлен новым PRIMARY в warm-пул (раньше отсутствовал в списке
вообще). Итоговое распределение PRIMARY по пулам: cold=base.org,
protocol=publicnode, logs=Tenderly (без изменений), oracle=dRPC (без
изменений), warm=blastapi — пять разных upstream'ов на пять hot-path пулов,
ни один дважды. `rpc_logs_pool.py` (Lava [2]) и Chainstack/Ankr (keyed,
не переизмерены на Virginia) оставлены как есть — обоснование в
`RPC_MAP_BASE.md` §2.5/§7. Тесты: 400/4, тот же baseline, без регрессий.
**Сознательно не сделано:** сам global per-URL rate limiter (пользователь
выбрал диверсификацию вместо синхронизации между пулами — риск для hot path
не оправдан проблемой, которая пока не проявлялась в бою); throttle-числа
(3 req/s и т.д.) по-прежнему не переоткалиброваны под Base.

**Седьмая волна (тот же день) — полный пересбор ВСЕХ позиций во всех пулах,
не только PRIMARY.** Пользователь указал, что шестая волна закрыла только
PRIMARY-слоты, а keyed-провайдеры (Chainstack/Ankr/dRPC-key/GetBlock/
BlockPI/Infura/Dwellir/Nodereal/Thirdweb-key) всё ещё стояли на dev-машинных
числах — классификатор заблокировал отправку `.env` на EC2 в пятой волне,
поэтому keyed-провайдеры не попали в ревалидацию. Решение: второй временный
EC2 + SSH SOCKS5-туннель (`ssh -D 1080`), `rpc_stress_test.py` запущен
**локально** через `HTTPS_PROXY=socks5h://127.0.0.1:1080` — ключи не
покидали машину, трафик шёл через Virginia (подтверждено внешним IP через
прокси). Полный разбор метода, находок и противоречий — `RPC_MAP_BASE.md`
§2.6. Три реальные находки: BlockPI/GetBlock были недооценены (в тоннельном
прогоне попали в тот же кластер, что confirmed-топ-5 — промотированы);
dRPC-key оказался заметно медленнее free dRPC вопреки предположению
"та же инфра" (исправлено); Ankr's getLogs-потолок был неверно
задокументирован как 10k, реально 1k (AllThatNode наоборот — 500k, не 100k,
апгрейд). Lava дала противоречие между direct (262-544ms, плохо) и
туннельным (640ms, тот же кластер что топ-5) прогонами — не разрешено,
демотирована по менее шумному direct-методу, задокументировано открыто как
наблюдаемый вопрос для боевого трафика.

Полностью пересобраны: `rpc_cold_pool.py`, `rpc_protocol_pool.py` (все 20
позиций каждый), `rpc_logs_pool.py` (15 позиций, ранг по потолку getLogs),
`sniper_oracle._ORACLE_LOGS_URL_POOL` (8 позиций), `position_breakdown_worker`
`_WARM_POOL_URLS`+`_direct_rpc_candidates` (GetBlock/BlockPI добавлены, ранее
отсутствовали в warm-пуле). `sniper_broadcast._BROADCAST_URLS` сознательно
НЕ тронут — `_do_broadcast_aio` запускает все 20 URL параллельно
(`asyncio.create_task`+`FIRST_COMPLETED`), порядок в списке не влияет на
исход гонки; добавлена явная пометка об этом в файле. Заодно найден и
починен баг в `scripts/rpc_stress_test.py`: `RPC_THIRDWEB_KEYED` никогда не
проверялся (список кандидатов скрипта не включал эту переменную) — Thirdweb-key
ни разу не попадал ни в один прогон, его текущее число (350-364ms) из
отдельной ad-hoc проверки при провижининге, не из этого скрипта. Тесты:
400/4, тот же baseline, ноль регрессий после каждого изменения.

**Восьмая волна (2026-08-12, тот же день) — orderflow-leak решение принято и
реализовано.** Пользователь выбрал двухуровневый race вместо плоского широкого:
узкий PRIMARY-тир (6 confirmed-fast провайдеров без переиспользованных v3-ключей
— `RPC_EXEC_PRIMARY`/`RPC_NATIVE`, `RPC_TENDERLY`, `RPC_DRPC`, `RPC_PUBLICNODE`,
`RPC_BLASTAPI`, `RPC_CHAINSTACK`, та же группа, что уже была помечена в
комментариях `sniper_broadcast.py` как "[1]-[6] confirmed fast, no reused key")
стартует первым; широкий FALLBACK-тир (14 оставшихся — keyed/reused-v3-key/
tail-latency, "[7]-[20]") подключается только если PRIMARY не дал победителя за
`_PRIMARY_TIER_TIMEOUT_SEC=0.25s`, ИЛИ все PRIMARY-задачи провалились раньше
дедлайна (эскалация не ждёт полный таймаут, если провал уже очевиден).
`_BROADCAST_COLLECT_TIMEOUT_SEC` пересчитан как `primary_deadline + HTTP_TIMEOUT
+ margin` (1.3s), чтобы FALLBACK при эскалации получал полный HTTP-таймаут, а
не убывающий остаток. Happy path (PRIMARY выигрывает — ожидаемый случай при
низком OEV-захвате на Base) не платит доп. latency вообще; цена эскалации (до
250ms) — tail-risk, оплачивается только если все 6 primary одновременно
недоступны.

`_BROADCAST_URLS` (объединённый список) сохранён для `init_broadcast_aio()`
(pre-warm aiohttp-сессий для ОБОИХ тиров, чтобы FALLBACK не был холодным при
первом реальном вызове) и `sniper_loop.py` (raw_rpc_sender warmup/логирование) —
эти два потребителя не участвуют в гонке напрямую, тиры их не касаются.

Тесты: `_do_broadcast_aio`-тесты, патчившие плоский `_BROADCAST_URLS`,
переведены на `_BROADCAST_URLS_PRIMARY`/`_BROADCAST_URLS_FALLBACK`; добавлены 2
новых теста — эскалация при полном провале PRIMARY (без ожидания дедлайна) и
гарантия, что FALLBACK НИ РАЗУ не вызывается, когда PRIMARY выигрывает (сам
leak-surface-контракт, не просто прохождение существующих тестов). 402 passed /
4 failed — тот же baseline (`test_morpho_discovery.py`×2,
`test_sniper_gates.py::TestHappyPath`×2) + 2 новых теста, ноль регрессий.

**НЕ закрыто в этой сессии:**
- Nodereal — ждать сброса месячной квоты или новый ключ.
- Infura (p50 ~1.3s), Dwellir×2 (getLogs — пустое тело ответа, неубедительно),
  GetBlock/Zan (getLogs-потолок не выяснен точно) — стоит перепроверить
  отдельно перед тем как доверять их месту в пуле.
- Chainstack WSS и Zan WSS подтверждены живыми, но не подключены ни к одному
  пулу (`WS_ORACLE_FALLBACK` — одиночный URL, не ротирующийся список).
- Decode-путь для oracle/competitor через newFlashblocks — не сделан, см. выше.
- WSS broadcast — не перепроверялся (Arbitrum-эра нашла его 10-300x медленнее
  HTTP-race; предполагается то же на Base, не подтверждено заново).
- Ротация переиспользованных v3-ключей должна быть скоординирована с Arbitrum
  (та же учётка на обоих чейнах) — Chainstack/GetBlock новые и независимые,
  этого риска для них нет.

**Аудит покрытия по коду 2026-08-12 (та же дата, отдельная проверка) — см.
`docs/RPC_MAP_BASE.md` §1.8:** проверка "что реально используется в коде" (не
по этому документу) нашла два самостоятельных RPC-списка, которые Phase 6.5
не коснулась — `workers/sniper_oracle.py _ORACLE_LOGS_URL_POOL` (250ms
hot-path oracle-confirmation) и `workers/position_breakdown_worker.py
_WARM_POOL_URLS`/direct-fallback (HOT position retry) — оба всё ещё несли
дословный Arbitrum-снимок 2026-06-10 (включая мёртвый Nodereal и нестабильный
GetBlock в горячем пути). Оба пересобраны на живых Base-числах из §1-2, плюс
попутные misleading-комментарии в 7 файлах ("arb1"/"Alchemy" в настоящем
времени про то, что давно указывает на base.org/Lava) поправлены. Тесты
после фиксов: 400/4, тот же baseline. Также уточнено: реальный us-east-1-тест
уже проводился ([[project-base-sequencer-location]]), но измерял latency до
P2P bootnode'ов (решение о регионе сервера), не HTTP-latency до RPC-провайдеров
из RPC_MAP_BASE.md — это две разные проверки, вторая всё ещё не сделана.
Найдена и задокументирована (не исправлена — нужно решение пользователя, не
код) архитектурная особенность: throttle в каждом RPC-пуле ограничивает только
своих вызывающих, не суммарную нагрузку на конкретный upstream-URL, который
может быть приоритетным одновременно в нескольких независимых пулах.

Исходный план сессии ниже сохранён как референс того, что было запланировано:

---

### Исходный план (не начата, 2026-08-11 до сессии выше)

Вынесено из ревью 6.3-R (P1-4) по решению пользователя. Задача: не «почистить два
мёртвых URL», а построить для Base то же, что есть в Arbitrum-сборке — много
провайдеров, распределённых по ВСЕМ путям движка (broadcast / cold multicall /
getLogs / receipt / confirm-precheck / oracle), с ролями и фоллбэками.

Вход в сессию:
- `docs/RPC_MAP.md` — Arbitrum-версия карты, образец нужного результата (роли,
  getLogs-лимиты, latency, MC×100).
- Живые пробы 2026-08-11 (см. §6.3-R P1-4) — стартовая точка, НЕ полный список:
  проверялись только 6 URL из текущего `_BROADCAST_URLS` и только двумя методами.
- `config.py`: ~25 провайдерских слотов стоят пустыми с пометкой «unverified on Base» —
  их надо либо заполнить проверенными Base-эндпоинтами, либо удалить как арбитрумный
  хвост.
- 🔴 **`RPC_WARM = https://base.llamarpc.com` — мёртв** (Cloudflare 521, перепроверено
  2026-08-11 в подсессии 2/2: резолв агрегаторов падал на нём после 429 у base.org).
  Это WARM-роль, а не broadcast-хвост, который уже отмечен в §6.3-R P1-4 — то есть
  дефолтный «тёплый» RPC движка сегодня не отвечает вообще. Первый пункт сессии.
- Новый потребитель к разведению по ролям: `RPC_FLASHBLOCKS_PRECONF`
  (`https://mainnet-preconf.base.org`) — сейчас единственный источник preconf-состояния,
  фоллбэка нет. Он же rate-limit'ится Cloudflare; в бою из us-east-1 нужен либо keyed
  провайдер с `newFlashblocks` (Alchemy/QuickNode/Chainstack/bloXroute), либо второй
  preconf-эндпоинт.
- Проверять надо не только «отвечает ли»: `eth_getLogs` range-лимит, поддержка
  Multicall3 батча ×100, реальная latency из целевого региона (us-east-1, см.
  [[project-base-sequencer-location]]), наличие write-метода, месячные квоты.
- Отдельным пунктом — осознанное решение по утечке orderflow: рассылка нашей raw-tx по
  публичным сторонним RPC отдаёт им наш поток до включения в блок. На Arbitrum пул
  сознательно сузили до sequencer+Alchemy; на Base аналога sequencer-эндпоинта нет
  (`RPC_EXEC_PRIMARY` пуст), поэтому решение надо принять явно, а не по умолчанию.

---

## 7. PHASE 7 — Контракт: `pay_kairos`, Camelot, редеплой (зависит от Phase 6) ✅ КОД ЗАКРЫТ (2026-08-12), деплой отложен

> **Ревью проведено 2026-08-12 (§7-R).** Сама Phase 7 подтверждена (селекторы, ABI,
> адреса Aerodrome, token0-порядок — всё проверено on-chain). Но ревью выявило
> **P0-блокер вне периметра Phase 7**: адреса Fluid-пулов остались арбитрумовскими и на
> Base указывают на другие пары → venue `fluid`/`split` гарантированно реверят. Плюс
> три находки P1/P2. Деплой в mainnet **не делать** до закрытия сессии A из §7-R.

**Сделано:** `pay_kairos`/Kairos Express Lane полностью удалены из обоих контрактов
(`FlashLiquidator.sol` v21, `FlashLiquidatorProtocol.sol` v3) и всех Python call sites
(`analysis/calldata_encoder.py`, `core/adapters/aave_adapter.py`,
`workers/decision_worker.py`, `workers/position_breakdown_worker.py`) —
`kairosEthReserve` переименован в `ethSweepReserve` (механизм оставлен, Kairos-обвязка
убрана). Camelot (Algebra, никогда не деплоился на Base) заменён на **Aerodrome
SlipStream** как второй swap-venue для LST — новый `IAerodromeSwapRouter` (не
переиспользует существующий `ISwapRouter`: разный ABI — SlipStream identifies pools
по `int24 tickSpacing`, не `uint24 fee`, и включает `deadline` в структуру, в отличие
от уже используемого SwapRouter02-интерфейса), три dispatch-ветки (`OP_AERODROME_LIQ`,
`OP_SPLIT_LIQ`, `OP_AERODROME_ATOKEN_LIQ`) переписаны, добавлен новый параметр
`aeroTickSpacing` во все три entry point (Camelot не требовал этого — fee был implicit
per-pool). Реальные адреса пулов + tickSpacing для 7 пар (cbETH/wstETH/weETH/ezETH/WETH,
LBTC/tBTC/cbBTC, AAVE/WETH) проверены on-chain через настоящий Factory (research-документ
дал неверный адрес — см. ниже) — все, кроме AAVE/WETH, имеют `tickSpacing=1`; таблица в
`config.AERODROME_TICK_SPACING`.

**Два реальных бага найдены и закрыты, не описанных в исходном плане:**
1. `WETH` в `FlashLiquidator.sol` был `constant` (не `immutable`) и всё ещё хардкожен на
   Arbitrum-адрес — как и весь `profitTokenList` в конструкторах обоих контрактов (все
   debt-токены были Arbitrum-адресами). Задеплой контракт как есть — все WETH-пути на
   Base были бы сломаны. Исправлено на реальные Base-адреса (`config.py DEBT_TOKENS`).
2. `deploy.js`/`deploy_protocol_morpho.js` хардкодили `OHIO_WALLET` и `OPERATOR_KEY_*`
   как литеральные адреса — это были буквально адреса **v3-кошелька и операторов на
   Arbitrum**. Деплой как есть дал бы Arbitrum-кошельку operator-права на Base-контракте.
   Исправлено: адреса теперь ВСЕГДА выводятся из тех же приватных ключей
   (`OPERATOR_KEY_1..4`/`MORPHO_OPERATOR_KEY_1..4`), что уже читает `config.py`, через
   `Wallet(pk).address` — захардкоженного второго набора адресов больше нет физически.
   `deploy_protocol.js` (2-arg конструктор) оказался нерабочим уже до этой сессии —
   `FlashLiquidatorProtocol` требует 3 арг. (Morpho) с 2026-07-20 (SR-C) — удалён как
   мёртвый, `deploy_protocol_morpho.js` единственный рабочий путь деплоя этого контракта.

**Research-документ скорректирован по ходу:** `le-base/docs/DEX_VENUE_RESEARCH_2026-08-11.md`
дал адрес Factory `0xeC8E5342...` — это оказался pool-implementation-контракт
(EIP-1167 template), а не факторка; реальная factory (`0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A`,
подтверждена через `SwapRouter.factory()`) найдена и все пулы переверифицированы заново.

**Не сделано / оставлено:** актуальный деплой в mainnet (правило Phase 7 плана +
[[project-le-base-dev-order-2026-08-04]] — явное подтверждение пользователя, отдельно);
`contracts/scripts/fork_liquidation_test.js` и `contracts/tests/morpho_liquidate.test.js`
остаются нерабочими legacy-артефактами — `morpho_liquidate.test.js` тестирует несуществующий
`FlashLiquidator.morphoLiquidate()` (падал уже до этой сессии, конструктор на 2 арг. вместо
4) и не связан с Phase 7 изменениями; чинить — отдельная сессия, не find-replace адресов.
Верификация вместо этого сделана вручную: полный деплой обоих контрактов на реальном Base
fork (hardhat) + проверка ABI-формы/констант/отсутствия Kairos-функций — все проверки
прошли. Тесты: 402 passed / 4 failed (тот же baseline), `npx hardhat compile` — 24010/24576
байт (566 headroom).

---

### 7-R Ревью Phase 7 ⚠️ (2026-08-12, отдельная сессия) — основа подтверждена, найден P0-блокер вне Phase 7

Отдельной сессией проведено полное ревью коммита `ed5f0275`. Проверялось не описание, а
код + on-chain состояние.

**Основа подтверждена независимой верификацией:**
- **Селекторы Python ↔ скомпилированный ABI** — все 12 живых совпадают побайтово (сверка
  `calldata_encoder.*_SELECTOR` против `artifacts/src/*.json`, tuple развёрнут рекурсивно).
  Три промаха (`LIQUIDATE_BALANCER`, `LIQUIDATE_V2`, `LIQUIDATE_WITH_BACKRUN`) — мёртвый
  код, унаследованный от v3; отсутствовал в ABI и там.
- **`abi.encode` ↔ `abi.decode` внутри контракта** (компилятор это НЕ проверяет) —
  согласованы во всех четырёх переписанных ветках, включая позицию нового `int24`.
- **Интерфейс Aerodrome верен**: роутер `0xbe6d8f0d…` несёт `exactInputSingle` именно в
  SlipStream-форме с `int24 tickSpacing` (селектор `a026383e` присутствует в байткоде),
  UniV3-fee-вариант (`414bf389`) отсутствует. `SwapRouter.factory()` → `0x5e7BB104…`.
- **Все 7 пулов** `AERODROME_TICK_SPACING` подтверждены через `Factory.getPool()` +
  `liquidity() > 0`.
- **token0-порядок в `uniswap_ws_worker`** (wstETH=`False`, weETH=`True`) перепроверен
  on-chain — корректен; это был настоящий fork-баг, найденный честно.
- SwapRouter02 / Aave Pool / Morpho Blue / Balancer Vault — живые на Base, `exactInput`
  4-полевой (SwapRouter02) формы присутствует.
- `pay_kairos` вычищен везде, сигнатуры всех 4 адаптеров консистентны с ABC.
- Тесты воспроизведены: **402 passed / 4 failed** — тот же baseline. Байткод 24010/24576.
- Оба «реальных бага» из коммита (Arbitrum-адреса в `WETH`/`profitTokenList`, хардкод
  v3-кошелька/операторов в деплой-скриптах) — настоящие и закрыты правильно.

**🔴 P0-1. Адреса Fluid-пулов остались арбитрумовскими; на Base это ДРУГИЕ пары.**
`workers/dex_liquidity_worker.py:130-134` (`_FLUID_LST_POOLS`) и
`workers/decision_worker.py:84-88` (`_FLUID_POOL_BY_SYMBOL`) содержат три адреса
байт-в-байт из v3. На Base по этим адресам **есть код** (Fluid деплоит детерминированно),
поэтому ни тесты, ни проверка «контракт существует» этого не ловят. Проверено через
Fluid resolver `0x05Bd8269A20C472b148246De20E6852091BF16Ff` → `getAllPoolAddresses()`
(18 пулов на Base):

| символ в коде | адрес в коде | что это реально на Base | правильный Base-адрес | availETH |
|---|---|---|---|---|
| weETH  | `0x667701e5…` | **wstETH/ETH**   | `0x3c0441b42195f4ad6aa9a0978e06096ea616cda7` | 0.07 |
| wstETH | `0x0b1a513e…` | **sUSDS/wstETH** | `0x667701e51b4d1ca244f17c78f7ab8744b4c99f9b` | 29.70 |
| ezETH  | `0xc8f989e9…` | **USDai/USDC**   | `0x5d538ae12f9539ac457cd5fdbdec02d5779f0971` | 7.10 |

Последствия: venue `fluid`/`split` выбираются в `profit_simulator` по ёмкости, прочитанной
из чужих пулов (для weETH завышена в ~420×), и гарантированно реверят on-chain — контракт
делает `approve(fluidPool, collateral)` + `swapIn(swap0to1=true)`, но token0 чужого пула —
другой токен; для «ezETH» token1 = USDC, а контракт ждёт native ETH → `ethReceived == 0` →
`revert "FL: fluid liq: zero ETH"`.

Корень — Phase 5 (§5.4/5.6), **но это ревью-находка именно к Phase 7**: коммит внёс в
`FlashLiquidator.sol:44-45` утверждение «*Fluid weETH/ETH pool, Fluid wstETH/ETH pool: see
config.py (Base-specific … Fluid is Base-native, was never Camelot/Arbitrum-specific)*»,
которое закрывает открытый вопрос как решённый и маскирует живой Arbitrum-артефакт в hot
path. Ровно тот же класс ошибки, что §5.6 «безопасное падение» (см. §5.7 находка №1).

**🟠 P1-2. 4 из 7 записей `AERODROME_TICK_SPACING` недостижимы; дефолт fail-open.**
Lookup в `decision_worker.py:141,188` всегда `(symbol, "WETH")`, а venue-набор
`LST_AERODROME_FLUID_SYMBOLS = {weETH, wstETH, ezETH}`. Записи LBTC/cbBTC, tBTC/cbBTC,
cbETH/WETH, AAVE/WETH не читаются никогда. Опаснее дефолт `.get(…, 1)`: если кто-то
добавит LBTC в venue-набор, lookup вернёт `tickSpacing=1` для несуществующего LBTC/WETH,
и контракт (умеющий только `collateral→WETH`) отправит своп в пустоту → revert. Нужен
fail-closed. Отдельно: Phase 6 research (§6.1, `DEX_VENUE_RESEARCH_2026-08-11.md`)
заключил, что LBTC ликвидируем **только** через Aerodrome (LBTC/cbBTC, $3.46M) — но
маршрут не-к-WETH не поддержан ни контрактом, ни роутингом, и §7 это не отразила.

**🟡 P2-3. Статические seed TVL на LST-пути остались арбитрумовскими.**
`analysis/dex_liquidity_model.py:72-85`: `("weETH","WETH") = 473_000` с комментарием
«Camelot ($219K) + Fluid ($254K)», `("ezETH","WETH") = 70_000` «Camelot V3 $45K + Fluid
$32K». Читаются в UniV3-fallback ветке `simulate_profit`, когда Aerodrome/Fluid-кэши
пусты (cold start ~90с после рестарта). Реальность Base: Aerodrome weETH $599k, wstETH
$2.87M. Формально это известный gap §5.6 (вся таблица `_POOL_TVL` — Arbitrum: WBTC,
USDC.e, ARB, LINK, tBTC/WBTC), но эти две записи лежат ровно на пути, который Phase 7
переписывала.

**🟡 P2-4. `deploy.js` тихо деплоит контракт без операторов.**
`loadOperatorAddresses()` вернёт `[]`, если `OPERATOR_KEY_*` не заданы — скрипт напечатает
«Adding 0 additional operators» и продолжит. В `.env` сейчас нет ни `PRIVATE_KEY`, ни
`OPERATOR_KEY_*`, ни `MORPHO_OPERATOR_KEY_*` (проверено). Старый v3-скрипт с хардкодом
адресов всегда добавлял операторов; новый может задеплоить контракт, о котором
операторские лейны движка не знают → все их fire упрутся в `"FL: not operator"` уже
после траты газа на деплой. Нужен fail-fast (это регрессия-побочка правильного по сути
фикса хардкода).

**⚪ Мелочи.** `get_aerodrome_price()` — ноль потребителей (WS пишет, никто не читает;
в v3 `get_camelot_price` был так же мёртв — не регрессия). `fork_liquidation_test.js`
полностью Arbitrum (WBTC/USDT/`0x794a61…`), `morpho_liquidate.test.js` сломан — честно
отмечено в §7 как оставленное.

**План фиксов (три сессии, по приоритету):**

*Сессия A — разблокировать LST-путь (P0, до любого деплоя):*
1. Решить: отключить Fluid на Base или починить адреса. **Рекомендация — отключить**:
   0.07 / 29.7 / 7.1 ETH против Aerodrome (wstETH $2.87M, weETH $599k) экономически не
   оправдывают поддержку venue.
2. Опустошить `_FLUID_POOL_BY_SYMBOL` и `_FLUID_LST_POOLS`, убрать `_fluid_max` из выбора
   venue в `profit_simulator` (ветки `fluid`/`split` становятся мёртвыми, остаются
   `aerodrome`/`uniswap`) и из `fire_swap_capacity_usd`.
3. Исправить ложный комментарий в `FlashLiquidator.sol:44-45`.
4. Тест-стражник: для каждого адреса пула в конфиге проверять `token0()/token1()` против
   ожидаемой пары. Это ловит весь класс «адрес из v3 существует на Base, но это другой
   пул» — единственная проверка, которая поймала бы P0-1.

*Сессия B — Aerodrome-роутинг (P1):*
5. `AERODROME_TICK_SPACING`: убрать дефолт `1` → при промахе не выбирать venue
   `aerodrome` (fail-closed).
6. Явно пометить 4 нечитаемые записи как «pending venue support» либо удалить.
7. Отдельным решением — поддержка не-WETH выхода (`collateral→cbBTC`) в контракте ради
   LBTC/tBTC. Это новая ветка в Solidity, не find-replace; полноценная задача Phase 8+.

*Сессия C — мелочи (P2):*
8. Пересчитать seed TVL под Base либо занулить (fail-closed на cold start).
9. `deploy.js` / `deploy_protocol_morpho.js`: fail-fast, если `OPERATOR_KEY_*` пусты.
10. Удалить 3 мёртвых селектора и неиспользуемый `get_aerodrome_price()`.

Ни один из фиксов в этой ревью-сессии на момент написания **не применён** — только
диагностика. **Все 10 пунктов закрыты отдельной сессией в тот же день, см. §7-R-B ниже.**

---

### 7-R-B Фиксы по итогам §7-R ✅ ЗАКРЫТО (2026-08-12, отдельная сессия)

Все три сессии (A/B/C) из плана выше сделаны за один проход, кроме пункта 7 (не-WETH
выход из контракта для LBTC/tBTC — сознательно оставлен Phase 8+, отдельная
Solidity-ветка, не find-replace). Проверено на реальном коде + on-chain, не по
описанию.

**Сессия A (P0):**
1. Решение: Fluid отключён (не починен) — экономика (0.07/29.7/7.1 ETH против
   Aerodrome $599k/$2.87M) не окупает поддержку venue.
2. `_FLUID_POOL_BY_SYMBOL` (decision_worker.py) и `_FLUID_LST_POOLS`
   (dex_liquidity_worker.py) удалены целиком (не просто опустошены — venue="fluid"/
   "split" вычищены из ветвления в `profit_simulator.simulate_profit()` +
   `fire_swap_capacity_usd()`, не только из lookup-словарей, чтобы дыра не
   всплыла снова при рефакторинге). `decision_worker._build_liq_calldata()`:
   ветки fluid/split убраны, стейл `venue="fluid"/"split"` падает в обычный
   `encode_liquidate()`. `update_fluid_liq_available()`/`get_fluid_liq_available()`
   удалены из `dex_liquidity_model.py` (нет больше потребителей).
3. Комментарий в `FlashLiquidator.sol:44-45` исправлен — Solidity-функции
   `liquidateFluid`/`liquidateSplit` оставлены как есть (недостижимы из Python,
   компилировать/передеплоивать контракт не потребовалось), но комментарий больше не
   утверждает «Fluid is Base-native».
4. Тест-стражник `tests/test_pool_address_guard.py` — 4 теста, реальные on-chain
   вызовы `symbol()`/`token0()`/`token1()` против `COLLATERAL_WHITELIST`,
   `DEBT_TOKENS`, `_AERODROME_LST_POOLS`, `_LST_WETH_PAIRS`, `_TBTC_ADDR`. Помечен
   `@pytest.mark.network`, `pytest.ini` теперь исключает `network` из дефолтного
   прогона (`-m "not network"`) — офлайн-принцип `conftest.py` не нарушен, гейт
   живёт в `tests/`, запускается явно `pytest -m network` перед деплоем. Проверено
   вживую на `mainnet.base.org` — все 4 теста green (с retry/backoff на 429 паблик
   RPC). Побочный рефактор: `_LST_WETH_PAIRS`/`_TBTC_ADDR` подняты с
   function-local в module-level в `dex_liquidity_worker.py` (были недоступны для
   импорта тестом).

**Сессия B (P1):**
5. `AERODROME_TICK_SPACING.get((collateral_symbol, "WETH"), 1)` →
   `.get((collateral_symbol, "WETH"))` + explicit `is not None` check;
   промах теперь падает в обычный `encode_liquidate()`, а не гадает
   `tickSpacing=1`.
6. 4 недостижимые записи (`cbETH/WETH`, `LBTC/cbBTC`, `tBTC/cbBTC`, `AAVE/WETH`)
   помечены в `config.py` явным блоком «pending venue support» с объяснением,
   почему текущий lookup их не видит.
7. Не сделано (сознательно, Phase 8+) — поддержка `collateral→cbBTC` выхода в
   контракте под LBTC/tBTC.

**Сессия C (P2):**
8. `analysis/dex_liquidity_model.py`: `("weETH","WETH")` и `("ezETH","WETH")`
   зануены (были $473k/$70k Arbitrum Camelot+Fluid данные) — fail-closed на
   cold-start вместо угаданного Base-числа. `("wstETH","WETH")` НЕ тронут
   (вне периметра этой находки, часть более крупного `_POOL_TVL`
   Base-rebuild — см. §5.6 «не сделано»).
9. `deploy.js`/`deploy_protocol_morpho.js`: `loadOperatorAddresses()`/
   `loadMorphoOperatorAddresses()` теперь проверяются ДО деплоя (не после) —
   пустой список без `ALLOW_NO_OPERATORS=true` в env → `process.exit(1)` с
   объяснением, вместо тихого «Adding 0 additional operators».
10. `LIQUIDATE_BALANCER_SELECTOR`/`encode_liquidate_balancer`,
    `LIQUIDATE_WITH_BACKRUN_SELECTOR`/`encode_liquidate_with_backrun`,
    `LIQUIDATE_V2_SELECTOR`/`encode_liquidate_v2` удалены из
    `calldata_encoder.py` (0 внешних вызывающих, подтверждено grep).
    `get_aerodrome_price()` удалён из `dex_liquidity_model.py` (0 потребителей);
    `update_aerodrome_price()` (writer) оставлен — вне периметра находки,
    `uniswap_ws_worker.py` его вызывает.

**Побочные правки тестов** (нужны были, чтобы существующие тесты не сломались от
удаления Fluid): `tests/test_phase5_fixes.py` (убран `patch.object(ps,
"get_fluid_liq_available", ...)` — атрибута больше нет),
`tests/test_corr_reverse_false_positive.py` (`test_split_venue_selector` переписан
в `test_split_venue_falls_back_to_plain_liquidate` — проверяет новое поведение
fail-through, а не удалённый `liquidateSplit`-путь).

**Verification:** `npx hardhat compile` чист. Полный pytest: **402 passed / 4
failed** — тот же baseline (упавшие тесты не в diff'е этой сессии), плюс 4 новых
network-теста (deselected по умолчанию, green при явном запуске). Морфо-путь
(`morpho_adapter.py`/`morpho_gate.py`/`profit_router.py`) не тронут вообще —
подтверждено до начала работы: он не использует `simulate_profit()`/`swap_venue`/
`AERODROME_TICK_SPACING`/Fluid ни в каком виде, весь P0/P1/P2 периметр этой сессии
чисто Aave-side. Mainnet-деплой по-прежнему не выполнялся.

---

## 8. PHASE 8 — Финальная верификация обособленности от v3

Чек-лист на "точно можно считать движок независимым":

```bash
cd liquidation_engine_base
# 1. Ноль упоминаний Arbitrum вне комментариев/доков
grep -rniE "arbitrum" --include="*.py" --exclude-dir=venv . | grep -v "^\s*#\|'''\|\"\"\""

# 2. Ноль ARB_/  _v3 в коде
grep -rn "ARB_\|_v3\b" --include="*.py" --exclude-dir=venv .

# 3. Ноль Timeboost/Kairos/Gattaca (после Phase 6-7)
grep -rniE "timeboost|kairos|gattaca" --include="*.py" --exclude-dir=venv .

# 4. Ноль общих путей/credentials с v3
grep -rn "liquidation_engine_v3\|le-key.pem\|3.21.95.71" --exclude-dir=venv .

# 5. Отдельная БД, отдельный .env, отдельный кошелёк — уже так с Phase 1,
#    перепроверить перед первым деплоем на сервер (не раньше, чем движок
#    отработает локально end-to-end — см. [[project-le-base-dev-order-2026-08-04]])
```

**Пункт 6 (добавлен по итогам §7-R, 2026-08-12) — валидация адресов по СОДЕРЖИМОМУ, а
не по наличию кода.** Пять grep'ов выше ищут *названия* (`arbitrum`, `ARB_`, `_v3`), и
именно поэтому они не поймали P0-1: адрес Fluid-пула не содержит слова «arbitrum», а
`eth_getCode` на Base возвращает по нему валидный контракт — просто это другая пара.
Тот же риск у любого унаследованного от v3 адреса пула/роутера/фида. Обязательная
проверка перед деплоем:

```
для каждого адреса пула в конфигах (Aerodrome, Fluid, UniV3, Morpho market params):
    прочитать token0()/token1() (или эквивалент) on-chain на Base
    сверить symbol() обоих токенов с парой, под которой адрес записан в коде
    → расхождение = адрес перенесён из v3, а не выведен для Base
```

Это должно жить тестом-стражником в `tests/`, а не разовой проверкой — иначе следующий
перенос адреса повторит ту же ошибку. Ср. [[feedback-oev-relay-forensics-method]]:
проверять надо предмет, а не метку на нём.

Пункт 4 особенно важен — пользователь явно просил "обособленный, не имеющий связи с v3
вообще". На сегодня (до Phase 3-7) `liquidation_engine_base/` физически отдельная
директория с отдельной БД, но **логически** всё ещё пронизан Arbitrum-архитектурой —
это и есть то, что закрывают Phases 3-7.

---

## 9. Рекомендуемый порядок сессий

1. **Phase 3** (rename) — самая безопасная, можно начать в любой момент, не блокирует
   ничего. ✅ ЗАКРЫТА 2026-08-05.
2. **Phase 4** (delete) — тоже безопасная, можно делать параллельно с Phase 3 или сразу
   после. ✅ ЗАКРЫТА 2026-08-05.
3. **Phase 5** (data/constants) — начать с пункта 5.3 (`fund_compound_wallets.py:60`
   intrinsic gas quirk) отдельно и первым, это единственное с риском реального падения
   транзакций; остальное — по порядку 5.1 → 5.2 → 5.4 → 5.5. ⚠️ ЧАСТИЧНО ЗАКРЫТА
   2026-08-05: 5.1/5.2/5.3/5.3b/5.5 закрыты, 5.4 закрыта частично (адреса/фиды/whitelist
   готовы, Uniswap fee-tiers/multi-hop/DEX TVL и ~10 других символьных структур — нет,
   см. §5.6).
4. **Phase 6 research** (без кода) — три независимые research-ветки, можно вести
   параллельно друг с другом и с Phase 5: (a) flashblocks/OEV-relay на Base, (b)
   публичный мемпул — гипотеза и её следствия для детекта конкурентов, (c) swap-venue
   для Camelot-замены (см. 6.1). Ни одна не блокирует другую. ✅ ВСЕ ТРИ ЗАКРЫТЫ 2026-08-11.
5. **Phase 6 implementation** — разбита на 2 подсессии (см. §6.3):
   - Подсессия 1 (cleanup+simplify) ✅ ЗАКРЫТА 2026-08-11: Kairos/Gattaca/Timeboost
     удалены, execution path сведён к единственному baseline, Base-тайминги в
     `attack_window_refresh_worker.py` закрыты.
   - Ревью подсессии 1 ✅ ЗАКРЫТО 2026-08-11 (см. §6.3-R): 3 неполных «попутных
     фикса» дочинены, 1 регрессия таймингов (predictive-arm) откачена, тесты 377/4.
   - Подсессия 2 (preconf-фид) ✅ ЗАКРЫТА 2026-08-11 (см. §6.3-B): WS оказался
     недоступен на бесплатном контуре — фид построен на HTTP `pending` (замер: сигнал
     на ~2с раньше запечатанного блока, 8/8 раундов); попутно закрыты два бага, из-за
     которых лог-детект оракула на Base был слеп (прокси вместо агрегаторов; `head−4`
     = 8с). Тесты 395/4.
6. **Phase 6.5 — RPC-карта Base** (см. §6.4) ⚠️ **значительно продвинута
   2026-08-11**, не закрыта — роли и фоллбэки провайдеров по всем путям
   движка переписаны под живые Base-результаты (`docs/RPC_MAP_BASE.md`),
   Alchemy заведён под RECEIPT/WS_ORACLE/preconf-WS. Открыто: явное решение
   по утечке orderflow, ревалидация с us-east-1 — обязательно до серверного
   этапа.
7. **Phase 7** (контракт) — ✅ ЗАКРЫТ ПО КОДУ 2026-08-12 (см. §7): pay_kairos удалён,
   Aerodrome SlipStream интегрирован, деплой-скрипты починены (два реальных бага
   найдены). Фактический деплой в mainnet по-прежнему требует явного подтверждения
   пользователя перед тратой газа — не сделан в этой сессии.
   - **Ревью Phase 7 ⚠️ проведено 2026-08-12 (§7-R)**: сама фаза подтверждена, но
     выявлен P0-блокер (арбитрумовские адреса Fluid-пулов) + 3 находки P1/P2. Фиксы
     разбиты на три сессии — **сессия A (отключить/починить Fluid) блокирует деплой**,
     сессия B (fail-closed tickSpacing, не-WETH маршрут для LBTC) и сессия C (seed TVL,
     fail-fast в deploy.js, мёртвый код) — нет.
8. **Phase 8** (верификация) — финальный чек-лист, делать после каждой фазы частично,
   полностью — перед тем как называть движок "готовым к серверу".

Правило [[project-le-base-dev-order-2026-08-04]] остаётся в силе: сервер/деплой не
трогаем, пока движок не прогнан локально end-to-end в paper/dry-run режиме на реальном
Base RPC.

---

## 10. Решения пользователя (2026-08-04, сессия 2)

Три вопроса из первой версии документа — закрыты, зафиксированы здесь как лог решений
(подробности встроены в соответствующие фазы выше, ссылки — рядом с каждым пунктом):

1. **DEX venue вместо Camelot** — решение: **качественный research, не угадывать**.
   Уточнение по ходу обсуждения: это вопрос про **своп-venue** (шаг "collateral → asset
   для возврата flash loan"), не про источник flash loan (тот уже решён — Aave Pool,
   Phase 2). Formalized как research-подзадача Phase 6 — см. §6.1: кандидаты
   (Uniswap V3 / Aerodrome / второстепенные), замер ликвидности по реальным парам
   whitelist, оценка сложности Solidity-интеграции, отдельный research-документ до
   изменений в коде/контракте.
2. **Судьба `competitor_audit_v3.py`/`competitor_latency_v3.py`** — решение: **просто
   удалить** (Phase 4), без релокации на сохранение. Обоснование пользователя:
   оригинал остаётся доступен в `liquidation_engine_v3/` — той же директории монорепо
   Radar, дублировать как "референс" незачем. Зафиксировано в §4.
3. **Глубина редизайна execution/broadcast (Phase 6)** — решение: **полный редизайн
   под Base**, не временная заглушка — но с сознательным переносом наработанных на
   Arbitrum принципов (latency-дисциплина, точность гейтов, детект конкурентов) там,
   где они применимы, и с явным допущением, что часть Arbitrum-сложности была ответом
   на конкуренцию с почти-монополистом (Atlas, ~96% захвата) и может оказаться
   overengineering в текущих условиях Base (0.1-8.6% захвата по précheck) — то есть не
   только "перенести", но и "проверить, не упростить ли". Разбор что переносится по
   духу / как есть / не переносится — см. §6.2.

---

## 11. Первый живой dry-run (2026-08-12)

Правило [[project-le-base-dev-order-2026-08-04]] выполнено: `FlashLiquidatorProtocol`
(Morpho) задеплоен на Base mainnet (`MORPHO_CONTRACT_ADDRESS` в `.env`), `SNIPER_DRY_RUN=true`.
Перед запуском прогнан on-chain address-guard (`pytest -m network tests/test_pool_address_guard.py`,
см. §7-R-B п.4) — 4/4 green на живом `RPC_WARM`. Затем `scripts/dryrun_morpho_demo.py`
против реального Base-состояния: real leg — 267 живых заёмщиков / 59+ watchlist-позиций
по 10 активам с реальными HF; FIRE leg (синтетический underwater-тикет) дошёл до
`[DRY_RUN] FIRE morpho ... → 0x36650e1e… [protocol_morpho]`, ничего не отправлено.
Технически контракт подхвачен корректно (`config.PROTOCOL_CONTRACTS["morpho"]`).

### Находка: 8/12 Chainlink-фидов молча теряли цену (не только в demo — в бою)

`bootstrap_prices()` (main.py) упал с `execution reverted, no data` на cbETH/wstETH/
weETH/ezETH/wrsETH/LBTC/EURC/syrupUSDC (4/12 вместо 12/12). Диагностика байткодом
(`eth_getCode` + селектор-скан) показала: эти 8 — Aave Price-Cap-Adapter контракты
("Capped ... → direct USD", §5.6), которые физически реализуют **только**
`latestAnswer()+decimals()` (старый `AggregatorInterface`) — селектора
`latestRoundData()`/`latestTimestamp()`/`latestRound()` в байткоде нет вообще, вызов
детерминированно ревертит. §5.6 в своё время верифицировала только
`decimals()`/`description()` (совпали) и ошибочно заключила "same shape as a plain
Chainlink USD feed" — сам интерфейс чтения не проверялся.

Тот же паттерн (`contract.functions.latestRoundData().call()` на `CHAINLINK_FEEDS`)
живёт и в боевом пути — `workers/price_worker.py._http_price_worker()` (HTTP-фоллбэк,
30-300s) и `_force_fetch_worker()` (post-revert recovery), плюс `workers/oracle_tx_worker.py`
bootstrap-цикл, который армирует Gate 12b (`set_onchain_round_seen`). Без фикса эти
8 активов не получали бы живую цену вообще ни по одному пути — WS `AnswerUpdated`
для 4 из них уже был задокументирован как мёртвый в `services/chainlink_aggregators.py`
(Phase 6, подсессия 2/2), HTTP-фоллбэк молча логировал ошибку и продолжал как ни в чём
не бывало.

**Фикс:** `config.CHAINLINK_LATEST_ANSWER_ONLY` (новый frozenset с 8 символами) +
ветка `latestAnswer()+decimals()` вместо `latestRoundData()` в `main.py`,
`workers/price_worker.py` (оба call site + расширенный `_CHAINLINK_ABI`) и
`workers/oracle_tx_worker.py` bootstrap. `round_id=None`/`updated_at=time.time()` —
у адаптера нет round-концепции вообще (пересчитывает live на каждый вызов), это
легитимный "always-overwrite" режим, уже использовавшийся для composite LST.
Заодно найдена и заблокирована (не удалена — добавлен guard, не убран код) мёртвая
ветка `_LST_RATIO_FEED_NAME`/`"wstETH_ETH"` в `_force_fetch_worker()`: Base не имеет
`_ETH`-ratio ключей в `CHAINLINK_FEEDS` вообще (прямые USD-фиды, §5.6), поэтому эта
ветка молча возвращала `None` для wstETH/weETH без единого лога.

Verification: полный `pytest` 402/4 (тот же baseline), повторный dry-run — 12/12
Chainlink-фидов грузятся, wstETH/cbETH/weETH/LBTC-позиции в watchlist получили
реальный `liq_price` вместо `$0.00`.

### Побочные находки, закрыты в этой же сессии

- **`tests/conftest.py:18`** — `RPC_WARM` дефолтился на `https://base.llamarpc.com`
  (мёртв, Cloudflare 521 — задокументировано ещё в §6.4 Phase 6.5), из-за чего
  `pytest -m network` молча SKIP'ал все 4 address-guard теста "unreachable" вместо
  реального прогона. Дефолт заменён на `https://base.lava.build` (тот же URL, что в
  `.env`, документирован в `docs/RPC_MAP_BASE.md` как живой).
- **`docs/RPC_MAP.md`** — оказался forked-дубликатом `liquidation_engine_v3/docs/RPC_MAP.md`
  (byte-identical), 100% Arbitrum-специфичный, ни разу не правился под Base. Удалён по
  решению пользователя (тот же принцип, что уже применялся к `competitor_audit_v3.py` в
  Phase 4 — оригинал доступен в соседней директории монорепо, дублировать незачем).
  `docs/RPC_MAP_BASE.md` (живая карта) поправлена, чтобы не ссылаться на удалённый файл.
- **USDe/cbXRP/SOL без цены вообще** — эти три (Morpho-only коллатераль, §5.7, не Aave-
  резервы) не имели записи в `CHAINLINK_FEEDS` вообще — `liq_price=$0.00` в watchlist,
  причина отличная от бага выше. Решение пользователя: **DEX-spot через Uniswap V3**
  (те же пулы, что уже верифицированы в §5.7 для свопа — `Factory.getPool()` против
  `(symbol, "USDC")` из `UNISWAP_FEE_TIERS`, тот же адрес, второй on-chain read).
  `config.DEX_SPOT_PRICE_FEEDS` (новый) + `workers/price_worker._dex_spot_price_worker()`
  (30s, пишет и `price_cache`, и `oracle_price_cache`+`set_onchain_round_seen`, иначе
  Gate 10-13 остался бы слеп для этих трёх) + one-shot сидирование в `main.py
  bootstrap_prices()`. Sanity-сверено с CoinGecko в тот же день (USDe $0.9997 vs pool
  $0.9997, SOL $76.27 vs $76.24, XRP $1.015 vs cbXRP-pool $1.0153 — все в пределах шума
  несмотря на пометку "thin" у cbXRP/SOL-пулов). **Риск, не устранён полностью и явно
  задокументирован в коде:** это single-block spot, не TWAP — тонкий пул манипулируем
  внутри одного блока; приемлемо для long-tail Morpho-активов вне прод-приоритета
  сейчас, но требует `observe()`-TWAP до наращивания размера по этим трём.

**Итог сессии:** 402/4 тестов (тот же baseline на всех этапах), повторный dry-run —
15/15 источников цены (12 Chainlink + 3 DEX-spot), все 10 активов watchlist с реальным
`liq_price`, FIRE leg по-прежнему достигает `[DRY_RUN] FIRE`. Mainnet-деплой Aave/Compound
контрактов по-прежнему не выполнялся (только Morpho); фактический сервер/прод-запуск
остаётся заблокирован явным подтверждением пользователя ([[project-le-base-dev-order-2026-08-04]]).
