---
name: project-le-base-aerodrome-v4-contract-2026-08-14
description: "le-base B3в закрыт — контракт FlashLiquidatorProtocol v4 с Aerodrome задеплоен на Base (0x204Ff7DB…), venue выбирается по прибыли; сервер ещё на старом коде"
metadata: 
  node_type: memory
  type: project
  originSessionId: ea029a7a-618c-4beb-b1d8-7535039eb3f0
  modified: 2026-08-14T12:50:10.541Z
---

2026-08-14, коммит `77617fa8`. **Контракт v4: `0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE`** (Base mainnet, задеплоен с локальной машины, байткод сверен — расхождения только immutables, все 4 оператора добавлены). Предыдущий v3 `0x36650e1ee9…` не сделал ни одного файра.

Что добавлено: `liquidateMorphoAerodrome` (OP=11) — плечо Aerodrome SlipStream (пул адресуется `int24 tickSpacing`) + опциональный UniV3-хвост mid→loan. Плюс исправлен корень B2 в контракте: `amountOutMinimum` = `repaidAssets + premium + minProfit`, а не `flashAmount + …`.

**Почему это было нужно:** на Base UniV3 выигрывает только для WETH/cbBTC против USDC. Потолок одного файра (0.5% глубины): cbETH→USDC $174→$19,560, wstETH→WETH $486→$13,288, AAVE→USDC $112→$6,435, weETH→WETH $140→$2,864, tBTC→USDC $123→$1,012. **LBTC вообще не имел UniV3-пула** — был неликвидируем, теперь $16,973 через LBTC/cbBTC.

Ключевые решения:
- venue выбирается **по деньгам**, не по глубине: `notional × [(1−fee)(1−slippage) − 1/LIF]`, при разнице <2% — более дешёвый/короткий маршрут (глубина статична, комиссии SlipStream динамические). Иначе cbBTC→USDC уходил бы в пул с fee 0.30% вместо прямого с 0.011%.
- Пулы Aerodrome берём ТОЛЬКО из фабрики, которую возвращает `factory()` нашего роутера: на Base есть чужие деплои SlipStream («Aerodrome SlipStream 3»), их пулы живые, но наш роутер до них не дотянется. Гуард — `tests/test_pool_address_guard.py::test_aerodrome_legs_pools_match_pair_and_factory`.
- `MORPHO_GAS_LIMIT` 800k→1.4M: замер на форке показал, что UniV3 2-hop стоит 947k, т.е. старый кап был НИЖЕ реальной стоимости маршрута.
- Форк-тест `contracts/tests/morpho_aerodrome.test.js` гоняет полную ликвидацию против реальных рынков/заёмщиков, подменяя только оракул рынка (`hardhat_setCode` + `MockMorphoOracle` с ценой в immutable — setCode копирует код, но не storage).

🔴 **Сервер Virginia всё ещё на старом коде и старом контракте, при `SNIPER_DRY_RUN=false`** — то есть с багом B1, при котором каждый файр ревертит. SSH недоступен (SG пускает `188.125.171.42/32`). См. [[project-le-base-b1-b4-fixes-2026-08-14]] и VIRGINIA.md.
