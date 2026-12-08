# le-base: форк v3 → Postgres → конфиг под Base (2026-08-04)

Итоговый документ по факту сделанной работы. План, по которому шла работа (с построчными
ссылками на код) лежит в `~/.claude/plans/steady-herding-alpaca.md` — этот файл его
краткое и проверяемое резюме на русском.

## Контекст и цель

Précheck (`le-base/docs/PRECHECK_BASE_2026-08-03.md`) подтвердил: следующий чейн — Base,
приоритетный протокол — Morpho Blue (крупнейший, ~100% живых заёмщиков, 0.1% OEV-захвата
против 96% на Arbitrum), Aave — почти бесплатный add-on (66.4% живых, 8.6% захват),
Compound — самый мелкий из трёх. Решение: не писать движок с нуля, а форкнуть
`liquidation_engine_v3/` (там уже есть рабочий multi-protocol `ProtocolAdapter` — Aave,
Compound, Morpho, все три живые на Arbitrum с 2026-07-20) в новую директорию
`liquidation_engine_base/` рядом с v3, и точечно патчить под Base. `le-base/` остаётся
домом для précheck-research, движок живёт отдельно.

Дополнительно решили: **все три адаптера оставить** (не резать до Morpho-only — Aave/
Compound достанутся «бесплатно» когда адреса контрактов Base будут подставлены), и БД
сделать **сразу Postgres**, а не SQLite — из-за истории конкретных инцидентов ниже.

Сделано **три фазы** (Phase 0-2 из плана). Phase 3 (реальный деплой контракта на Base,
тратит газ) и Phase 4 (переработка sequencer-feed/broadcast под flashblocks Base) —
осознанно отложены, см. раздел «Что НЕ сделано» ниже.

---

## Phase 0 — форк директории

`rsync` копия `liquidation_engine_v3/` → `liquidation_engine_base/`, с исключением:
`venv/`, `__pycache__/`, `.pytest_cache/`, `logs/`, `cache/` (артефакты, не путать с
пакетом — см. инцидент ниже), `.env`, `*.db`/`*.db-wal`/`*.db-shm`, `.DS_Store`.
Плюс `contracts/node_modules/` (442М, воспроизводимо через `npm install`, тоже вычищено).
Новый venv (Python 3.11) создан с нуля, не скопирован (в скопированном venv абсолютные
пути были бы битые).

### 🔴 Инцидент №1: `cache/` — исключили ПАКЕТ, а не только рантайм-кэш

Флаг `--exclude='cache/'` был задуман для рантайм-кэшей (RPC/price-кэши), а по факту
удалил из форка **весь Python-пакет** `cache/` — 31 файл, 532К (`position_cache.py`,
`price_cache.py`, `compound_watchlist.py`, `execution_state.py` и т.д. — то, что
импортируют `main.py`, воркеры, `watchlist_snapshot_publisher.py`). Обнаружено при первом
прогоне тестов (`ModuleNotFoundError: No module named 'cache'`). Исправлено —
довскопирован весь `cache/` из v3 (проверено: только `.py`-файлы, никаких персистентных
данных внутри, так что довоскопировать было безопасно).

### 🔴 Инцидент №2: `docs/` — обнаружено и исправлено уже ПОСЛЕ основной сессии

При просьбе сохранить этот самый итоговый документ обнаружилось, что `docs/` в форке
растерял почти всё содержимое (осталось 28К вместо изначальных 964К сразу после rsync —
пропали `docs/fixes/`, `docs/fixesfromdashboard/`, `docs/miltiprotocols/`,
`docs/refactor/` и штук 10 корневых `.md`). Конкретной команды-виновника в истории сессии
не нашлось. `liquidation_engine_v3/docs/` не тронут (проверено `git status` — чисто),
поэтому потерянное восстановлено оттуда `rsync`-ом один в один (964К, дифф файловых
списков — пустой, т.е. полное совпадение). **Вывод на будущее**: перед тем как считать
форк «готовым», сверять `du -sh <dir>/*` между `v3` и `base` по каждой поддиректории —
дешёвая проверка, которая поймала бы оба инцидента раньше.

---

## Phase 1 — SQLite → Postgres

### Почему

В истории v3 — три отдельных задокументированных инцидента из-за single-writer file-lock
модели SQLite: `FIX-WAL-LOCK` (2026-06-15) и `FIX-DB-LOCK-30S` (2026-07-04, убил
breakdown×4 + near_cascade на 17+ часов), плюс уничтожение прод-БД чужим WAL-файлом при
rsync 2026-05-29. Всё это структурно снимается MVCC в Postgres — новый движок начинается
без этого класса багов вместо того чтобы тащить его в Base.

### Что сделано

- **`db/schema.sql`** переписан на диалект Postgres. Все таблицы из старого `schema.sql`
  **плюс** ~20 блоков `ALTER TABLE ADD COLUMN`, которые раньше жили внутри Python
  `init_db()` (накопленная история миграций живой прод-БД) — теперь просто вшиты
  напрямую в `CREATE TABLE`, потому что le-base стартует с чистой БД и реплеить историю
  миграций незачем. Убрана таблица `timeboost_rounds` (специфична для Arbitrum
  Timeboost/Kairos — на Base аналога нет), оставлены `svr_events`/`orderflow_signals`/
  `revert_cooldowns` (это общие концепции мониторинга OEV/ордерфлоу, не завязаны на
  Timeboost конкретно).
- **`db/database.py`** переписан:
  - Класс-обёртка `_PGConnection` воспроизводит sqlite3-шный шорткат `conn.execute(sql,
    params) → Cursor` (которого нет у psycopg2 — там нужен явный `conn.cursor()`), и
    переводит `?`-плейсхолдеры в `%s` на лету. Благодаря этому **все ~155 существующих
    вызовов `conn.execute(...)` по всему файлу не пришлось трогать вообще**.
  - `psycopg2.extras.DictCursor` — проверено эмпирически, что его строки ведут себя
    идентично `sqlite3.Row`: работают и `row[0]`, и `row["col"]`, и `dict(row)`.
  - Зарегистрирован глобальный тайпкастер `NUMERIC → float` — у Postgres `ROUND()` не
    существует для `double precision`, требуется `::numeric`, а это возвращает
    `Decimal`, который бы молча ломал арифметику типа `Decimal - float` (например, в
    `tg/bot.py`'s подсчёте профита).
  - `init_db()` упрощён до однократного применения `schema.sql` — реплей ~20
    exception-swallowing ALTER-блоков больше не нужен (см. выше про чистую БД).

### Два реальных бага, вскрытых ИМЕННО портом на Postgres (в SQLite их не было)

1. **`COALESCE(<TIMESTAMP-колонка>, '0')`** — старый sqlite-трюк «NULL сортируется
   первым». В Postgres строковый литерал `'0'` не парсится как timestamp вообще, и
   Postgres проверяет тип литерала сразу, независимо от того, нужна ли фактически ветка
   NULL — падает с `DatetimeFieldOverflow`. Нашлось в двух местах
   (`get_resurrection_candidates`, `get_deep_scan_borrowers`). Починено через нативный
   `ORDER BY col ASC NULLS FIRST` (у Postgres ASC по умолчанию — `NULLS LAST`, обратно
   тому что было нужно).
2. **«Отравление» общей транзакции**: один и тот же connection, переданный в несколько
   независимых запросов подряд, каждый в своём `try/except` (было в
   `analytics/liq_pipeline_report.py`) — если ОДИН запрос падает, Postgres помечает ВСЮ
   транзакцию как aborted, и каждый следующий запрос на этом же connection тоже падает
   (`InFailedSqlTransaction`), хотя у каждого свой try/except который это тихо глотает.
   У SQLite такого поведения нет вообще — баг был невидим в v3. Обнаружено эмпирически:
   отчёт показывал «liq_gate_skips table not yet created», хотя таблица реально была
   создана и пустая. Починено — каждая `_q_*()`-функция теперь открывает своё
   собственное соединение. Отдельно проверено `db/database.py` на этот же паттерн —
   там всё чисто (везде одно соединение на один запрос).
- **`services/watchlist_snapshot_publisher.py`** — раньше писал во ВТОРОЙ, отдельный
  SQLite-файл `watchlist_live.db` (второй, ранее незамеченный источник WAL-contention).
  Теперь пишет в ту же общую Postgres-таблицу `watchlist_live` через общий пул.
- Переведены на общий пул: `scripts/cleanup_closed_borrowers.py`,
  `analytics/canary_v3.py`, `analytics/full_report_v3.py`,
  `analytics/liq_pipeline_report.py` (плюс у последнего убран устаревший авто-детект
  файла `liquidation_engine_v2.db`, на который он был захардкожен ещё с v2).
- Тесты: `tests/test_db_busy_timeout.py` удалён (тестировал PRAGMA-концепцию, которой
  больше не существует). `tests/test_resurrect_scan.py` и
  `tests/test_inactive_null_evidence.py` переписаны на фикстуры с реальным Postgres
  вместо временного sqlite-файла.

### Результат тестов

**378 из 382 зелёные.** Оставшиеся 4 — не связаны с миграцией: 2 (`TestHappyPath`)
совпадают с известным baseline из памяти проекта, ещё 2 (`test_morpho_discovery.py`,
`_fetch_borrowers` AttributeError) — проверено, идентичный баг существует и в v3
(тест ссылается на несуществующее имя функции, реальная называется
`_fetch_market_borrowers`).

---

## Phase 2 — конфиг под Base

`config.py` + ещё 8 файлов:

- **`CHAIN_ID`**: 42161 → **8453**. Плюс те же 42161, что были захардкожены в обход
  `config.CHAIN_ID` в 6 местах: `main.py`, `services/morpho_census_api.py`,
  `analytics/canary_v3.py`, `tg/bot.py` (×2), `scripts/smoke_morpho_discovery.py`,
  `contracts/scripts/migrate_eth.py` (×2), `contracts/hardhat.config.js` (×3).
- **RPC-пул**: вместо ~40 накопленных за месяцы Arbitrum-провайдеров (с эмпирическими
  замерами getLogs-лимитов, latency и т.д., ничего из этого не проверено на Base)
  оставлены **только 7 бесплатных провайдеров**, которые précheck реально
  просмотрел (`le-base/research/census/rpc_pool.py`): `mainnet.base.org`,
  `base.llamarpc.com`, `base-rpc.publicnode.com`, `base.drpc.org`, `1rpc.io/base`,
  `rpc.ankr.com/base`, `base.meowrpc.com`. Остальные (Tenderly, BlastAPI, Nodies,
  Pocket, Infura, NodeReal, Tatum, BlockPI и т.д.) оставлены пустыми с пометкой
  «unverified on Base» — не придуманы, а честно помечены как непроверенные.
- **Timeboost/Kairos/Gattaca**-секция оставлена «выключенной» (не удалена, чтобы было
  видно где будущая Base-интеграция может встать) — у Base (OP Stack) нет аналога
  посекундного express-lane аукциона Timeboost; ближайший аналог — flashblocks
  (~200мс предподтверждения), архитектурно другой механизм, требует отдельного
  research-спринта (Phase 4, ниже).
- **Адреса контрактов** — подставлены и **живьём проверены on-chain через
  `w3.eth.get_code()`**:
  - `AAVE_POOL_ADDRESS` = `0xA238Dd80C259a72e81d7e4664a9801593F98d1c5` (code_len=1933)
  - `MORPHO_BLUE_ADDRESS` = `0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb` (code_len=15623)
  - `MULTICALL_ADDRESS` не менялся — `0xcA11bde05977b3631167028862bE2a173976CA11`,
    один и тот же адрес Multicall3 на всех EVM-чейнах, включая Base.
  - **Занятный момент**: адрес Morpho Blue на Base — это ТОТ ЖЕ адрес
    (`0xBBBB…`), который на Arbitrum был по ошибке захардкожен в
    `FlashLiquidatorProtocol.sol` как MORPHO-константа и был там мёртвым
    (`code_len=0`) — это и чинили в SR-C (плана Phase C), переведя его на
    constructor-supplied `immutable`. На Base этот же адрес — живой и правильный
    core. Значит для Base **не нужно менять Solidity вообще**, только передеплоить
    с этим адресом как параметром конструктора (это и есть отложенная Phase 3).
  - `AAVE_DATA_PROVIDER` оставлен **пустым** — précheck его не проверял (нужен был
    только Pool-адрес), брать «на глаз» не стал. Адреса Compound Comet-рынков на
    Base — та же история, тоже не заполнены.
- **Побочный баг найден и починен в `tg/bot.py`** (был и в v3, не я его внёс): 5 мест
  вида `getattr(config, "ARB_RPC_NATIVE", "https://arb1.arbitrum.io/rpc")` —
  на самом деле в `config.py` атрибут называется `RPC_NATIVE` (без `ARB_`-префикса,
  префикс есть только у имени env-переменной), так что `getattr` ВСЕГДА тихо
  проваливался в захардкоженный дефолт-URL, что бы ни стояло в конфиге. Раньше это
  «случайно работало», потому что дефолт был Arbitrum-адресом. Теперь бы это тихо
  слало Telegram-бот (например, команду `withdrawETH`) на неправильный чейн. Починено
  на `getattr(config, "RPC_NATIVE", "https://mainnet.base.org")`.

### Верификация Phase 2

```
CHAIN_ID = 8453                       (RPC вернул тот же chain_id — подтверждено)
AAVE_POOL_ADDRESS   → code_len=1933   (живой контракт)
MORPHO_BLUE_ADDRESS → code_len=15623  (живой контракт)
MULTICALL_ADDRESS   → code_len=3808   (живой контракт)
grep "42161" по всему liquidation_engine_base/ — 0 совпадений
```

---

## Что НЕ сделано (осознанно, не забыто)

- **Phase 3 — деплой контракта.** Передеплой `FlashLiquidatorProtocol.sol` на Base
  (`contracts/scripts/deploy_protocol_morpho.js`, chainId 8453, Morpho-адрес выше как
  аргумент конструктора) — тратит реальный газ с реального кошелька, должен быть
  отдельным явно подтверждённым шагом, не частью форка.
- **Phase 4 — исполнение/broadcast под Base.** `services/sequencer_feed.py` (сырой
  бинарный WSS-фид секвенсера Arbitrum — на Base такого нет), `core/execution_paths.py`
  (деление path_a/path_b заточено под Timeboost-тайминг), `workers/sniper_broadcast.py`
  (Gattaca/Kairos как primary-путь broadcast), `analysis/svr_bundle_detector.py`
  (логика детекта OEV построена на допущении «нет публичного мемпула», которое на
  Base/OP Stack **неверно** — там мемпул виден). Всё это скопировано как есть (движок
  импортируется и работает в режиме «Base RPC, Arbitrum-broadcast-логика выключена»),
  но требует отдельного research-спринта по flashblocks-модели Base, прежде чем
  переписывать по-настоящему — гадать сейчас означало бы наступить на те же грабли,
  что и на Arbitrum (сначала построили под gross-поток ликвидаций, потом только
  узнали про 96%-захват Atlas).
- Адрес `AAVE_DATA_PROVIDER`, адреса Compound Comet-рынков на Base — искать по
  официальному address book, не угадывать.

## Где что лежит

- План с построчными ссылками на код: `~/.claude/plans/steady-herding-alpaca.md`
- Память проекта: `project_liquidation_engine_base_fork_2026-08-04.md` (в auto-memory)
- Локальный Postgres (Homebrew, v17) уже поднят и используется для тестов — БД
  `liquidation_engine_base`, строка подключения по умолчанию
  `postgresql:///liquidation_engine_base?host=localhost` (`.env` ещё не заведён,
  `DATABASE_URL` пока берёт этот дефолт).
- Порядок работы дальше — см. [[project-le-base-dev-order-2026-08-04]]: сначала
  движок доводится локально, сервер/деплой — только после этого.
