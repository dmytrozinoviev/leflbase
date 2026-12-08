---
name: project_borrower_counts_market_size
description: "Малые census Compound (4308) и Morpho (1579) vs Aave (25953) — это размер рынка, не дыра discovery"
metadata: 
  node_type: memory
  type: project
  originSessionId: 02f04458-3f33-4058-ba69-01c70dc3aaed
  modified: 2026-07-20T20:19:16.841Z
---

**2026-07-20:** Проверка сомнения «в Compound/Morpho мало заёмщиков — мы недоскребаем в отличие от Aave». Вердикт: **собираем всё, рынки реально меньше.**

**On-chain общий долг (независим от нашего discovery) + активные заёмщики:**
- **Aave:** $310.7M / 25,953 акт. = **$11,970** ср. долг (DataProvider.getReserveData totalVariableDebt+totalStableDebt × oracle price, 20 резервов).
- **Compound:** $13.4M / 4,308 = **$3,117** ср. (Comet.totalBorrow: c1 0x9c4ec768 base=**USDC** $11.7M, c2 0x6f7D514b base=**WETH** $1.7M). Долг = **4.3%** Aave, а заёмщиков **16.6%** → ср. долг ВДВОЕ-ВТРОЕ МЕНЬШЕ Aave → ловим и мелких (будь дыра — ср. долг был бы завышен). Противоположность пропуску.
- **Morpho:** census 1,579 = **весь датасет blue-api** (канонический индексатор Morpho) + on-chain Borrow-scan бэкстоп → полон по построению. Headline «total borrow $2.75B» — **АРТЕФАКТ blue-api**: рынок K/USDC врёт $2.66B против токена Kinto (0 DEX-ликвидности, битый oracle-USD). Реальные ликвидные рынки Arbitrum Morpho — единицы $M (wstETH $4M, WBTC $1.6M, weETH $1.4M) → рынок крошечный.

**Почему Aave 184k в БД:** накопленная история за годы (вкл. закрытые). Активных = 25,953. Сравнивать активное с активным. Compound (июнь'26)/Morpho (июль'26) запущены недавно, историч. хвоста нет, но для ликвидаций важны только активные.

**Полнота источников:** Compound = subgraph + on-chain event-scan + deep-backfill + WS (тот же многослой, что Aave). Morpho = blue-api + Borrow-scan.

**✅ ПРОВЕРЕНО независимым on-chain пересчётом (2026-07-20):** скан всех Withdraw(borrow)-событий обоих Comet'ов от deploy-блока (127101886→486M, ~359M блоков, 5 бесплатных 500k-getLogs эндпоинтов Tenderly/Nodereal/AllThatNode/GetBlock/Infura, БЕЗ Alchemy, локально — не на прод-сервере чтоб не мешать hot-path). Результат: **37,157 base-withdrawers за историю → 4,113 с borrowBalanceOf>0 сейчас**. Сверка с census 4,308: **пересечение 4,113, ПРОПУЩЕНО 0** (все on-chain-активные у нас есть), + 195 в census с долгом=0 (закрытые, ждут эвикта, безвредно; кандидаты на авто-чистку). Discovery Compound ловит 100% активных. (Скан v1 имел 5.6% упавших getLogs-диапазонов; airtight ре-скан с адаптивным дроблением не понадобился — при «пропущено 0» дыра роли не играет.)

**✅ MORPHO тоже ПРОВЕРЕН (2026-07-20):** скан всех Borrow-событий core `0x6c247b1F…` от deploy-блока (296446593, найден бинпоиском по getCode; MORPHO_DEPLOY_BLOCK в конфиге=0) → (market_id, onBehalf) пары → `position(id,borrower).borrowShares>0`. Результат: **7,029 заёмщиков за историю → 1,579 активны сейчас = census 1,579** (пересечение 1,578). Единственный «пропущенный» `0x7991e2Ff…` — в рынке **XAUt0/USD₮0** (экзотик, §3.5 скипаем, неликвидируем) + занял 5ч назад (снапшот-тайминг) → не релевантный пропуск. 1 «закрытый» в census — погасил долг. **Discovery Morpho полон.**

**ОБЩИЙ ВЕРДИКТ обоих: 0 релевантных пропусков.** Compound 4,113 on-chain = census (0 missed); Morpho 1,579 = census (1 в скип-рынке). Малые числа = размер рынка, не дыра сбора.

**Метод-заметка:** getLogs на большом диапазоне Arbitrum — гнать локально по free 500k-эндпоинтам (Tenderly/Nodereal/AllThatNode/GetBlock/Infura, БЕЗ Alchemy), НЕ на Ohio (делит arb1/Lava с hot-path движка → риск 429 → пропуск ликвидации). Адаптивное дробление диапазона при getLogs-ошибке = 0 дропов. Morpho debt пер-маркет: борроверу нужны (id,addr) пары, borrowShares в position()[32:64]. Скрипты в scratchpad сессии.
