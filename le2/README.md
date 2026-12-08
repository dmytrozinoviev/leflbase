# le2 — ликвидационный движок Base, вторая версия

Начат 08.12.2026 с нуля. Предшественник — le-base v1 (`../archive/liquidation_engine_base/`), выключен 29.11.2026.

## Статус

📐 **Проектирование.** Кода нет. Ждут решения владельца (§5 ревью): капитал на флот EOA, сервер, объём старта
(S1 Morpho за разлоком Atlas + S2 Moonwell платный разлок), журнал вместо Postgres.

## Документы

| файл | что |
|---|---|
| [`docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md`](docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md) | **итог ревью v1** и направление v2: архитектура, стратегии, процесс, вопросы владельцу |
| [`docs/2026-12-08_NEXT_STEPS.md`](docs/2026-12-08_NEXT_STEPS.md) | **дальнейшие шаги**: решения D1–D5, фазы 1–5 с задачами и критериями выхода (статусы ведём здесь) |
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
