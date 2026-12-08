# Шаг 0 стратегии «солвер Atlas» — исследование 14.11.2026

Только чтение цепи и WS; ничего не отправлялось, бонда нет. Итоги — `.claude/ATLAS_SOLVER_STRATEGY.md` §6.
⚠️ Base = **0.2 с на блок** (≈432k блоков/сут), не 2 с.

| Файл | Что делает |
|---|---|
| `ws_probe.py N` | подписка `solver_subscribe userOperations` на `wss://svr-bid-endpoint.chain.link/ws/solver` на N с (без ключей) |
| `scan3.py A B tag` | `eth_getLogs` EntryPoint Base `0x583dcfef…` — `SolverTxResult` + `MetacallResult` (publicnode держит 10–20k блоков) |
| `econ2.py` / `econ3.py logs out mod i` | экономика каждого metacall: премия по оракулу рынка Morpho, ставка, газ (ethPaidToBundler + surcharge), проскальзывание = выигрыш пулов (адреса с Swap-событием) по ценам оракула |
| `vq.py` + `Q.sol` | котировщик любого V3-пула (Uni/Aerodrome CL/Pancake) через `eth_call` с подменой кода: swap → callback → revert(amount0, amount1). Собрать: `forge build --contracts Q.sol -o out` |
| `cf.py mod i` | контрфакт «мы — солвер с флешем и продажей в той же tx»: жадная раскладка залога по ≤4 пулам (6 шагов) на блоке N−1, наша прибыль = выручка − долг − газ×1.3 − ставка победителя×1.002 |
| `quote.py`, `ours.py`, `dump.py` | официальный QuoterV2 Uniswap (сверка `vq.py`), контрфакт только cbBTC, разбор потоков одной tx |
| `data/econ_all.json` | 531 metacall (ставка ≥ 0.001 ETH), 04.11 ~19:00 – 14.11 07:30 UTC |
| `data/cf_all.json` | 140 раундов с остатком победителя > $100 и наличием пулов |
| `data/ws_20min_*.jsonl.gz` | 20 мин потока аукционов (все сети), 14.11 07:12–07:32 UTC |

Ограничения: цена залога — оракул рынка в блоке metacall; проскальзывание наших продаж — состояние N−1 без чужих сделок
в блоке; реакция победителей на нашу ставку не моделируется; издержки инвентарных солверов (хедж/хранение) не видны.
