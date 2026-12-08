---
name: project-v6-batch-contract-2026-10-30
description: MorphoBatchLiquidatorV6 0x27c5fA31… задеплоен 30.10 (ff09d97f) — пачка с отбором на цепи + maxPrice-порог для «стоящих» выстрелов; движок ещё НЕ подключён
metadata:
  type: project
---
V6 = `0x27c5fA3137E5225905E9Ab76EcAa912Afd2F0652` (Base, deploy tx 0xd04d17a8…, 30.10 ~20:05 UTC, owner 0x567E0065, 4 оператора MORPHO_OPERATOR_KEY_1..4, approveMorpho USDC/WETH/cbBTC/EURC). Код `contracts/src/MorphoBatchLiquidatorV6.sol`, тест `contracts/foundry/MorphoBatchLiquidatorV6.fork.t.sol` (9/9, FORK_URL=publicnode, -j 1), деплой `contracts/scripts/v6/deploy_v6.sh` (идемпотентный --configure).
batch(mp, borrowers[], minEach, minGross, minProfit, deadline, maxPrice, legs[bps]) — дизайн 0x4da50 ([[project-morpho-base-leftover-competitors-2026-10-30]]).
Форк 30.10 (блок 53298518 + цена после разлока 7.62164200e38): 50/50 хвоста, 2.06M газа, $63.26; до разлока 414k газа, с maxPrice 43.9k.
Порядок в кадре (запись fblat 18.10, 65 кадров): до metacall ни одной tx с меньшим tip; после — 270 меньших / 4 больших (опоздавшие) → tx в пуле с tip < metacall встаёт сразу за ним.
✅ Движок LIVE 30.10 20:10:41 (792c85fd): workers/v6_batch, полоса V6_LANE=0x1cD78507 (#4), V6_DAILY_CAP_USD=1; приёмка — по первому раунду с целями за top-12.
**Why:** владелец велел деплоить пачку после разбора конкурентов.
**How to apply:** fork-by-txHash на бесплатных узлах — 429; форкать конец блока N−1 + vm.mockCall price().
