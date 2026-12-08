# Пакет фазы 2 «на сеть» — Monad / Mantle / Gnosis (11.10)

Обобщение проб HyperEVM (H1/H4/H5/H10) и Avalanche (A0/A3/A4/A5) на `--chain`, чтобы разбирать хвост очереди §12.2
одним прогоном. Сетевые константы — `scripts/p2lib.py` (`NET`: Morpho, главное семейство удара, реестр Curvance).

| шаг | скрипт | что делает |
|---|---|---|
| G0 | `g0_fix.py` | дочитывает события скана `segment=unknown` (сканы до фикса nonnull 09.10 05:34: Mantle 406, Gnosis 725) |
| A0 | `../avalanche/scripts/a0_breakdown.py` | разрез по эмиттерам: год / 90 сут, победители, месяцы, пары, призы |
| G1 | `g1_census.py` | Aave-пулы (marketId, оракул, по резерву LT/бонус/заморожен, дерево источника до агрегатора: DualAggregator = SVR, OCR2, Pyth, API3, RedStone), Morpho-рынки, Euler, Comet, **Curvance** (реестр → менеджеры → токены, перепись topic0) |
| G3 | `g3_trigger.py` | для событий ≥ $100: последнее обновление источника цены до ликвидации (та же tx / тот же блок / N+1…2 / …), индекс, газ, пушеры |
| G4 | `g4_book.py` | книга заёмщиков (все Borrow с развёртывания, Aave v3 и v2-форки, Morpho) и кривая удара −5…−40% |
| G5 | `g5_exit.py` | выход залога → USDC через LI.FI на $1k…$1M |
| C1 | `c1_curvance.py` | Curvance (Monad): все `Liquidated` за год, премия = залог − погашенный долг по часовой цене |

Запуск — Hetzner `~/research/ms/p2/`: `setsid bash p2_pack.sh <chainId> [с какого шага] &` (раннер `../run_probe.sh`,
TG на каждый шаг, каталоги `~/research/runs/p2_<id>_<шаг>_*`); C1 — `c1_after.sh` (после пакета Monad).

**Уроки прогона 11.10:**
- Обход дерева источника по одному eth_call на геттер (~20 на адрес) упёрся в 429 → узлы в `_pace`-охлаждении, G1
  Mantle/Monad висели 55 мин при CPU 0 (py-spy: `_pace`). Фикс — все геттеры адреса одним Multicall3 + кэш фидов
  (Monad: пул 4.5 мин → 18 с). Снимать — `kill PID` (не `pkill -f` из ssh: убивает свой же `bash -c`).
- G1 не находит оракул у Aave v2-форков (`ADDRESSES_PROVIDER()` нет, у v2 — `getAddressesProvider()`): Lendle Mantle
  досчитан отдельным `g4_lendle.py`.
- G3 без потолка Euler (в A0 он есть: премия ≤ залог − долг) — годовая сумма G3 по Monad раздута Euler-событиями;
  классы 90 сут не затронуты.
