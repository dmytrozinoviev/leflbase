---
name: project-v3-e3-corr-model-aave-source-2026-09-28
description: "E3 v3 Arbitrum 28.09 — фантомы weETH/WETH не от «рыночного фида weETH» (гипотеза ревью опровергнута), а от композита LST, отстающего от WETH; wstETH-фид движка ≠ фид Aave"
metadata:
  node_type: memory
  type: project
  originSessionId: 6a17708f-fb18-4b55-af4f-6958d990cefa
  modified: 2026-09-28T14:47:39.521Z
---

E3 (28.09.2026, коммиты 6009ec4a + b4c96f78 в `s3-a3-util-monitor`; на прод не выкачено — общий деплой §10.5) — модель корр-пар v3 = источник цены Aave.

**Опровергнуто:** гипотеза ревью §3.3 «модель берёт рыночный фид weETH/ETH». Ончейн: адаптер Aave weETH `0x258a…` = `RATIO_PROVIDER 0x20bAe7e1…` (weETH/eETH Exchange Rate) × `BASE_TO_USD 0xbd41…` — ровно те же фиды, что слушает движок. У wstETH/rETH база та же `0xbd41…` (= фид WETH).

**Настоящий корень фантомов:** оракульную цену WETH пишут 5 путей (sequencer_feed calldata, oracle_tx_worker, sniper_oracle ×3), композиты LST (ratio × WETH) пересчитывает только price_worker WS/HTTP → после каждого раунда ETH `weETH_USD/WETH_USD` в модели = ratio × WETH_old/WETH_new. 11.09 13:40–14:05: ETH +6% (шаги до +1.6%/мин), курс Aave неподвижен 1.103384 → фантомы 0.98–0.99.

**Вторая находка:** ratio wstETH движок берёт с рыночного `WSTETH / ETH` `0xb523…`, Aave — с `wstETH-stETH Exchange Rate` `0xb1552c…`. При депеге stETH модель увидела бы депег, Aave — нет.

**Фикс (6009ec4a, реплей: 11.09 каждый блок 10 150/10 150 в 0.1%, фантомов 48→0):** флаг `ARB_CORR_PRICE_FROM_AAVE_SOURCE` — `_corr_ratio_hf` = r(coll)/r(debt) из `getRatio()` адаптеров (опрос `_onchain_ratio_worker` 15 с), ETH сокращается по построению.

**Why:** Внутри семейства ETH отношение цен Aave не зависит от ETH/USD — любая модель, где ETH/USD не сокращается точно, даёт фантомы в памп/дамп.
**How to apply:** Для других лендингов/корр-пар сначала читать `getSourceOfAsset` → адаптер → его базовый фид и ratio-провайдер, и только потом строить модель. Связано: [[project-v3-arbitrum-full-review-2026-09-28]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [v3 E3 28.09 (6009ec4a): фантомы weETH/WETH = композит LST отстаёт от WETH (5 путей записи WETH), НЕ рыночный фид; wstETH-фид движка ≠ Aave; флаг ARB_CORR_PRICE_FROM_AAVE_SOURCE, реплей 11.09 фантомов 48→0](project_v3_e3_corr_model_aave_source_2026-09-28.md)
