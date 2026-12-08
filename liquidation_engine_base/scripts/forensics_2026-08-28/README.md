# Форензика пролива 2026-08-28 (cbADA/USDC)

Скрипты, которыми собран разбор `docs/fixes/2026-08-28_PROLIV_CBADA_MISS_AND_RPC_DEGRADATION.md`.
Все читают **бесплатные публичные RPC** (`base.drpc.org`, blockpi, 1rpc) и blue-api — Alchemy не трогают.
Запуск: `./venv/bin/python scripts/forensics_2026-08-28/<файл>` из корня `liquidation_engine_base/`.

| файл | что делает |
|---|---|
| `liqscan.py` | все `Morpho.Liquidate` на Base за диапазон блоков (кто, кого, сколько) |
| `probe3.py` | HF конкретной позиции по блокам (архивное чтение market/position/oracle.price) |
| `probe4.py` | `BASE_FEED_1/QUOTE_FEED_1` оракула рынка → `description()` Chainlink-фида |
| `probe6.py` | то же для второго рынка заёмщика (cbDOGE) |
| `probe7.py` | события заёмщика в одном рынке за N дней |
| `probe8.py` | события заёмщика по ВСЕМ рынкам (фильтр по topic2/topic3) |
| `census_check.py` | покрытие blue-api по рынку: сколько заёмщиков с долгом, есть ли адрес в выдаче |

Блоки/адреса зашиты под кейс 28.08 — правь константы вверху файла под новый разбор.
