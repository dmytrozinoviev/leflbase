---
name: project_aave_compound_collateral_whitelist_gap
description: "Сверка коллатераля Aave/Compound с COLLATERAL_WHITELIST — ezETH единственный чинимый пропуск (Compound), остальное корректно"
metadata: 
  node_type: memory
  type: project
  originSessionId: 02f04458-3f33-4058-ba69-01c70dc3aaed
  modified: 2026-07-20T19:00:28.659Z
---

**2026-07-20:** По следам Morpho-анализа [[project_morpho_rwa_tail_unliquidatable]] проверили, не пропускаем ли Aave/Compound-заёмщиков из-за UniV3-only контракта + гейта `COLLATERAL_WHITELIST` (16 токенов). Aave-путь тоже гейтит: `analysis/liquidation_call_monitor.py:211` → `reason=collateral_not_whitelisted`.

**Метод:** on-chain `getReservesList`+`getConfiguration` (Aave, критерий **LiqThr>0**, не LTV — LTV=0 значит лишь «нет новых депозитов», existing позиции ликвидируемы) + `numAssets`/`getAssetInfo` по 2 Comet'ам Compound (USDC.e `0x9c4ec768`, USDC `0x6f7D514b`). Диф с whitelist → проверка UniV3-ликвидности отсечённых через DexPaprika.

**Найденные коллатерали НЕ в whitelist:**
- **ezETH** (Renzo LRT) — ⚠️ ЖИВОЙ коллатераль в ОБОИХ Compound-Comet'ах + **есть реальный UniV3-пул ezETH/WETH** → механически ликвидируем, но НЕ в whitelist = чинимый пропуск. Ликвидность тонкая (~$60k все venue). **Единственный actionable кандидат на добавление в whitelist.**
- **tETH** (Treehouse ETH) — живой Compound-коллатераль, но **0 DEX-пулов** (редим-only) → скип корректен по механике.
- **wUSDM** (Wrapped Mountain USDM) — Compound USDC.e Comet, UniV3-пул есть но **пустой** (vol=0) → скип корректен.
- **FRAX** (Aave LiqThr 72%, LTV=0 legacy) — ликвидность мертва ($325, депег $0.32) → скип корректен.
- **EURS** (Aave LiqThr 67%, LTV=0 legacy) — глубину не мерили, низкий приоритет (LTV=0 legacy).

**Вывод:** значимого потока Aave/Compound НЕ теряем (в отличие от 66% Morpho-хвоста). Единственный реальный watch-item — **ezETH на Compound**.

**Скан 4308 Compound-заёмщиков on-chain (2026-07-20, Multicall3 `collateralBalanceOf`+`borrowBalanceOf`+`isLiquidatable`):**
- **ezETH: 41 заёмщик, ~$414k коллатераля**, топ $160k/$85k/$23k/$21k/$18k. Многие с реальным долгом (USDC.e Comet: $23–54k; второй Comet 0x6f7D514b = **ETH/WETH-base, 18 дец** — ezETH-держатели занимают WETH под ezETH). **`isLiquidatable`=False у ВСЕХ** → сегодня ничего не теряем, но это ЛАТЕНТНАЯ дыра: при просадке ezETH крупная позиция уйдёт под HF<1 и движок её СКИПНЕТ (`collateral_not_whitelisted`).
- **tETH: пыль** ($54, 3 адреса). **wUSDM: 0.** Оба закрыть.

**ИТОГ по ezETH (глубина замерена on-chain 2026-07-20 — НЕ добавлять в whitelist):** физ. балансы пулов на Arbitrum по всем venue: UniV3 ezETH/WETH (4 тира) = **~$3.2k** (пулы пустые, высокий `liquidity L` = обманка concentrated), Camelot V3 = **~$11k**, Fluid = **$0**, Balancer Vault ezETH ≈ **$0**. **ВСЕГО ~$14k на весь Arbitrum** → ezETH атомарно не продать даже на $10k. Выход только через нативный редим Renzo (не атомарно). Значит ezETH — **неликвидируем по механике** (как RWA-хвост Morpho), НЕ чинимый пропуск. $414k ezETH-коллатераля под долгом = риск самого Compound, не наша упущенная прибыль.

**Ответ на «добавлять ли другие DEX (Camelot V3/Fluid/UniV4) в контракт» — для Aave/Compound НЕТ:** (1) весь whitelisted blue-chip и так глубже всего на UniV3 (Aave-движок торгует в бою месяцами); (2) единственный не-whitelisted коллатераль с заёмщиками (ezETH) мёртв на всех venue; (3) tETH/wUSDM/FRAX/EURS мертвы везде. ROI расширения контракта ≈ ноль. (Morpho: маргинально только XAUt0 на Camelot.)

**Методология:** доверять ТОЛЬКО on-chain балансам пула / симуляции свопа, НЕ агрегированному `liquidity_usd` DexPaprika — на ezETH он завысил глубину в ~20× ($61k против реальных ~$3k UniV3). Контракт свопает только UniV3 SwapRouter02 (`exactInput`), см. [[project_morpho_rwa_tail_unliquidatable]].
