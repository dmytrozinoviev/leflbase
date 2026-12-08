# Скрипты фиксов 2026-08-28

Сопровождают `docs/fixes/2026-08-28_PROLIV_CBADA_MISS_AND_RPC_DEGRADATION.md` §5.
Все читают **бесплатные публичные RPC** и blue-api — Alchemy не трогают
(`feedback_no_alchemy_for_adhoc_checks`).
Запуск из корня `liquidation_engine_base/`: `./venv/bin/python scripts/fixes_2026-08-28/<файл>`

| файл | что делает |
|---|---|
| `resolve_perimeter_feeds.py` | P1: blue-api → все рынки Base → для рынков с коллатералем периметра читает `BASE_FEED_1/2`, `QUOTE_FEED_1/2` оракула и `description()`/`decimals()`/`latestRoundData()` каждого фида. Так добыты ADA/DOGE/XRP/SOL-фиды и обнаружено, что WETH/cbBTC были подписаны на фиды Aave, а не Morpho. Ротирует RPC при 429. |
| `rpc_pool_health.py` | P3: по одному `eth_blockNumber` на каждого провайдера `rpc_protocol_pool` + роли WARM/NATIVE. Печатает ИМЯ и статус — URL с ключом не печатается никогда. Отвечает на «кого чинить/выкидывать» (402 = квота, 401 = ключ отозван). |

Форензика самого пролива — в соседней `scripts/forensics_2026-08-28/`.
