# le2 — ликвидационный движок Base, вторая версия

Начат 08.12.2026 с нуля. Предшественник — le-base v1 (`../archive/liquidation_engine_base/`), выключен 29.11.2026.

## Статус

🔄 **Фазы 1 и 2 готовы в коде (08.12): ядро без стратегий + данные (фиды, книги Morpho и Moonwell, пулы DEX, аудитор
раундов). 96 тестов без сети, 4.9k строк, 45 параметров.**
🔄 **16.12 ≈20:00 — 3а п.1:** `main.py` разрезан на процессы — наблюдатель (`engines/observer.py`) и движок Morpho
(`engines/morpho.py`, книга только по рынкам с Dual); юнит `le2-morpho` в `deploy/`, на сервер не выложен; 192 теста,
7.05k строк. План сессий — «Следующая сессия (с 17.12)» п.3.
🔄 **16.12 вечер:** гонка в книге Morpho (источник `drift`) исправлена; G19 — место остановки цикла в `loop_lag.where`; G19 — виновник остановок цикла: кодек multicall на `eth_abi` → ручной кодек aggregate3 (aggregate3 написан заново, не перенос lec); (а) — предикат второго фида ✅ в коде (`[m1] second_move`); капитал — старт 3 ETH; Lite V3 — деплой позже; 184 теста. План сессий — «Сессия 16.12 вечер».
✅ **16.12 день (коммиты `1f862d4`, `5916321`): G18 закрыт** — модель газа ног по площадкам, `gas_base` 158k, реплей с лимитом ×1: откатов 0, газ ÷ модель 0.74–1.09; Lite V3: перевод прибыли owner в выстреле, риск «рост цены после размера» — ≈2% ликвидаций, ⏳ предикат второго фида или ветка в контракте; ⏳ ставка b0. Дальше — план сессий §4 «Следующая сессия (с 16.12 вечер)».
🔄 **16.12 днём — решения владельца в коде:** consume по залогу (`[m1] consume_by`), Lite V3 — размер `seizedAssets` от ядра (прибыль на контракте пробовали — владелец вернул перевод owner в выстреле), модель газа ног по площадкам (калибровка G18: факт/модель 0.93–1.13), `loop_lag` (G19); ревью агентом — мелочи исправлены, ⏳ три вопроса по Lite V3 до деплоя (план §4 «Ждём пробы», 16.12 ≈13:20). 167 тестов Python, 18 Foundry на моках + 2 форк-теста (`test/variants/LiteV3Old.sol` — только для замера газа).
✅ **16.12, сессия 2 закрыта:** реплей M1 — «истинно и минус» 0, впереди победителя 3 из 18 (хвост); consume 0.22; cutoff по раунду оракула (84% денег за разлоком, 11% — cutoff); до подключения M1 — G18 (модель газа) и ставка b0. `docs/2026-12-16_POUR_0306_CHECKS.md`; 162 теста.
🔄 **15.12 вечер-2, до проб — каркас M1 (сессия 5), аудитор, стенд реплея:** `strategies/morpho_unlock.py` (M1 «Morpho
за разлоком», 360 строк, только поставляет `Plan`; в `main.py` **не подключён** — тень после разрезки 3а), раздел
`[m1]`; аудитор считает продажу metacall по пулам (таблица `sales`, сводка `consume`), разлоки — в снимке книг; стенд
реплея пролива `research/replay_0306/` (запуск на `pylnist`). **160 тестов** Python, 66 параметров. Ревью агентом —
12 замечаний исправлены (в т.ч. `vt_lane`: `Plan.max_tip`, `Plan.on_rearm`). Форки на `pylnist` после сбора: Lite V3 — 9/9 ок, но газ
437k–1 052k (цель ≤ 300k не выполнена, решение владельца); форк 2459 — «условия истинны, а минус» 0 из 56; слоты пулов.
🔄 Реплей пролива идёт на `pylnist` (итог в TG). ⏳ Итог тени — 16.12 10:47 UTC.
🔄 **15.12 вечер, сессия 3б до проб (код до чисел сессии 2, числа — параметрами):** ворота по пулам `dex/gates.py`
(перенос v1 SS3: √P по тикам + строгая глубина L), разметка классов и «кто взял» в аудиторе, ставка по классу
`exec/bid.py`, кодировщик Lite V3; стенды для `pylnist` — форк 2459 (`research/fork_2459/`), форк Lite V3 на блоках пролива
(`contracts/test/MorphoLiteV3.fork.t.sol`), слоты пулов (`tools/pool_slots.py`). **136 тестов** Python, 17 Foundry,
ядро 5.2k строк, 57 параметров. Ревью агентом — замечания исправлены.
🔄 **15.12, пауза тени (до итога сессии 1):** полы G10 (tip ≥ 10 gwei по R0, maxFee ≥ 1.3), постановка заранее G11 в `vt_lane`, контракт **Lite V3** (`contracts/`, Lite V1 + `maxSeized`, 16 тестов Foundry), сбор данных сессии 2 на `pylnist` (`research/pour_0306_s2/`); **121 тест** Python. Сбор сессии 2 ✅ закончен 15.12 15:29 UTC; итог тени — 16.12 10:47 UTC (план сессий §4 «Ждём пробы»).
🔄 **15.12, сессия 1:** сервер `le2-base` поднят, 105 тестов; **фаза 1 принята** (`vt_probe` 2/2); проба R0: стоящие tx включаются при ≥ 10 gwei (11/11), при 2–5 gwei — нет (0/17); исправлены G12 (перекат тем же хешем) и G13. Данные проб — `docs/probes/`. Moonwell выключен флагом `moonwell_off` до сессии 11 (G16); тень 24 ч — по Morpho. Итоги — `docs/2026-12-15_POUR_0306_REVIEW_AND_SESSIONS.md` «Сессия 1. Итоги 15.12».
Фаза 0 закрыта: капитал ≈$4000 (≈2.75 ETH), отдельный сервер AWS, старт S1 + S2, журнал + снимок, Python 3.12 asyncio
(`docs/2026-12-08_PHASE0_DECISIONS.md`). Статусы фаз — `docs/2026-12-08_NEXT_STEPS.md`.

## Устройство (что есть сейчас)

| путь | что |
|---|---|
| `main.py` | точка входа: `--engine observer` (по умолчанию) или `morpho`; `--smoke` — проверка окружения и сети за ≈10 с |
| `engines/` | процессы на общем ядре `core` (поток, книга Morpho, фиды, снимок, census, сторож, heartbeat): `observer` — все книги, Moonwell, аудитор, TG-команды, tx не шлёт, ключей не держит (юнит `le2-base`, данные `data/`); `morpho` — движок E1: книга Morpho по рынкам с Dual (отсечённые пересматриваются каждый час), пулы DEX, флот, `vt_lane`, проба порога (юнит `le2-morpho`, данные `data/morpho/`, `flock` на `data/morpho/LOCK` — один экземпляр, адреса флота — `data/morpho/WALLETS`, пересечение с другим живым процессом → отказ старта) |
| `chain/` | `rpc` (пул OK/NEG/FAIL, карантин лимитов, счётчик «узел × пул × метод»), `feed` (головы и логи), `base_time`, `gas` (base fee, L1 fee, потолок tip), `signer` (coincurve), `codec`, `multicall` |
| `exec/` | `validity` (предикаты, отправка в секвенсер с хеджем), `nonce` (счётчик цепи на блоке ub), `wallet_fleet` (одна цель — один EOA), `vt_lane` (единственный исполнитель стоящих tx; полы tip/maxFee G10; постановка заранее на answer(R+1) — `on_round` G11), `bid` (ставка по классу G5: доля маржи ÷ газ, потолок класса `[bid]` и баланса, пол G10 не поднимает), `vpool_probe` |
| `ops/` (фаза 2) | `snapshot` (снимок книг `data/book.json.gz`, атомарно), `tg_bot` (команды `/status /pause /resume /book /rounds`; доступ — `LE2_TG_USERS`) |
| `ops/` | `config` (pydantic + toml, ≤100 параметров, флаги с датой удаления), `journal` (JSONL по суткам), `tg` (IPv4), `control` (пауза общая для процессов: `data/STOP` и `data/PAUSE`; сторож exit 3) |
| `networks/base/network.toml` | данные сети: узлы, окна, кошельки (секреты — только `.env`, образец `.env.example`) |
| `oracle/aggregators.py` | прокси → агрегатор, тип (OCR2 / Dual), слоты раунда и разлока Atlas, предикаты для validity tx, разбор `AnswerUpdated` / разлока / `transmit`, подмена фида для `eth_call`, сверка раскладки слотов с цепью на старте |
| `protocols/morpho/` | `math` (целочисленная копия Morpho Blue), `book` (все рынки контракта: дельты событий + сверка с цепью по кругу, цели раунда без RPC, confirm под подменой фида одним `eth_call`), `encode` (calldata Lite, слот позиции, страж), `census` (посев из индексатора Morpho) |
| `protocols/moonwell/` | `math` (копия Comptroller), `book` (рынки, фиды через обёртки OEV, двухфазное чтение позиций, цели раунда, страж). Calldata — в фазе 4 вместе с контрактом |
| `dex/` | `pools` (состояние и окно тиков CL-пулов; список — `networks/base/pools.json`, 128 пулов), `router` (своп по тикам, налив кусками, общая ёмкость на раунд, бронь под продажу Atlas), `gates` (ворота G3: условия validity tx на √P пулов маршрута и L ≥ доля·L₀, допуск бисекцией по выходу фиксированных ног, `[gate]`) |
| `audit/` | `round_auditor` (раунд → цели по модели → ликвидация на цепи: кто, idx, tip, газ, премия, выход по переводам, была ли цель в книге; класс b0/tail/dust/cutoff/no_atlas по metacall залога и кто взял atlas/we/rival — G6), `store` (SQLite `data/audit.sqlite`, пишет отдельный поток; покрытие, отчёт и сводка по классам; новые колонки дописываются в старую базу) |
| `tools/vt_probe.py` | приёмка фазы 1: полный цикл validity tx на mainnet (сухо по умолчанию) |
| `tools/retention_probe.py` | проба удержания R0: пары A/B на свежих кошельках, условие storage, итог в TG (сессия 1) |
| `tools/shadow_report.py` | итог тени наблюдателя: покрытие ликвидаций, lag, CPU, RPC/429, тревоги — пуш в TG (сессия 1) |
| `tools/pool_slots.py` | золотые векторы слотов √P и L пулов по площадкам (с сервера; до них условие L — только Uniswap V3) |
| `tools/seed_books.py` | посев книг перед первым стартом и после простоя дольше ≈28 ч (сухо по умолчанию, только чтение) |
| `deploy/` | `provision.sh` (чистая Ubuntu 24.04 → под le2), `deploy.sh` (сухой по умолчанию, без `--delete`), юниты `le2-base.service` (наблюдатель) и `le2-morpho.service` (движок, `--install-morpho` — с согласия владельца); сервер `le2-base` 32.197.24.84 (`ssh le2`) с 15.12 |
| `contracts/` | Foundry: `src/MorphoLiteLiquidatorV3.sol` (Lite V1 + `maxSeized`, сессия 4), `test/` на моках (`forge test`); форк на блоках пролива `test/MorphoLiteV3.fork.t.sol` — с сервера (`FOUNDRY_PROFILE=fork`, `--isolate`, векторы — `research/pour_0306_s2/fork_vectors.py`) |
| `research/replay_0306/` | сессия 5: реплей пролива — M1 против победителей вне Atlas (anvil + Lite V3, раунд по `oracle.jsonl`, точки b0·mc / end·b / bw·pre); `run.sh` — только на `pylnist` |
| `research/pour_0306_s2/` | сессия 2: `make_inputs.py` → `fetch_s2.py` (сбор на Hetzner `pylnist`, бесключевые, малыми дозами) → `analyze_s2.py` (разбор локально); вне бюджета строк движка, `data/` — вне git |
| `research/fork_2459/` | форк cbXRP 2459 на коде le2 (план, ставка, ворота, Lite V3 на anvil) против вектора v1 «0 из 24»; `run.sh` — только сервер |
| `strategies/` | `morpho_unlock.py` — M1 «Morpho за разлоком» (b0 + хвост; по transmit и заранее на answer(R+1)); не подключён до тени сессии 6 |
| `tests/` | `golden/` — векторы из v1 и цепи; `unit/` — исполнитель, поток, конфиг, отправка (без сети) |

Запуск локально: `.venv/bin/python -m pytest` (сеть не трогают). Сетевые прогоны — только на сервере.

## Документы

| файл | что |
|---|---|
| [`docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md`](docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md) | **итог ревью v1** и направление v2: архитектура, стратегии, процесс, вопросы владельцу |
| [`docs/2026-12-08_NEXT_STEPS.md`](docs/2026-12-08_NEXT_STEPS.md) | **дальнейшие шаги**: решения D1–D5, фазы 1–5 с задачами и критериями выхода (статусы ведём здесь) |
| [`docs/2026-12-15_POUR_0306_REVIEW_AND_SESSIONS.md`](docs/2026-12-15_POUR_0306_REVIEW_AND_SESSIONS.md) | **ревью le2 по проливу 03–06.12**: классы по реальным деньгам, пробелы кода G0–G11 и откуда брать их в v1, движки по классам, план сессий 1–11 (ред. 3: инвентарь сервера, секретов и кошельков перед сессией 1) |
| [`docs/2026-12-08_PHASE0_DECISIONS.md`](docs/2026-12-08_PHASE0_DECISIONS.md) | **решения фазы 0**: раздача $4000 по EOA, сервер, хранилище (разбор), стек, мнение о порядке работ |
| [`docs/review_v1/01_MONEY.md`](docs/review_v1/01_MONEY.md) | срез: деньги — хронология P&L, что выиграло, экономика рынка, причины проигрышей |
| [`docs/review_v1/02_PATHS_STRATEGIES.md`](docs/review_v1/02_PATHS_STRATEGIES.md) | срез: все пути Morpho/Moonwell, Atlas/SVR и солвер, полосы и кошельки |
| [`docs/review_v1/03_EXECUTION_CONTRACTS.md`](docs/review_v1/03_EXECUTION_CONTRACTS.md) | срез: исполнение (validity tx, предикаты, ставка), контракты, дублирование |
| [`docs/review_v1/04_ARCHITECTURE.md`](docs/review_v1/04_ARCHITECTURE.md) | срез: архитектура ядра v1 — поток данных, конкурентность, config, БД, ценные куски |
| [`docs/review_v1/05_LESSONS_BASE_INFRA.md`](docs/review_v1/05_LESSONS_BASE_INFRA.md) | срез: сеть Base (Denim, validity, Atlas), 30 уроков → правила, RPC, сервер, lec как скелет |

## Откуда что берём

- **Скелет** — малое ядро lec (`../archive/liquidation_engine_core/`, LIVE на Hetzner `pylnist`, `/opt/lec`):
  rpc, wallet, sender, journal, tg, сторож, deploy.
- **Знания Base** — точечно из `../archive/liquidation_engine_base/`: `services/validity_tx.py`, `services/base_time.py`,
  слоты агрегаторов (`workers/vt2_transmit.py`, `workers/mw_vt.py`, `services/chainlink_aggregators.py`),
  математика Morpho (`services/morpho_positions_fetcher.py`) и Moonwell (`analysis/moonwell_hf.py`),
  роутер `core/adapters/morpho_v5_router.py`, контракт `contracts/src/MorphoLiteLiquidator.sol`.
- **Справка** — паспорта `../.claude/*.md` (VIRGINIA, MORPHO_PATHS, MOONWELL_PATHS, ATLAS, RPC_MAP) описывают v1.

## Правила

Целевой размер — 6–9k строк Python и не больше 100 параметров. У каждого флага есть дата удаления. Каждая стратегия
укладывается в 500 строк и только поставляет план, а исполняет его общее ядро. Выключенный путь удаляется из кода.
Приёмка — по событию.
