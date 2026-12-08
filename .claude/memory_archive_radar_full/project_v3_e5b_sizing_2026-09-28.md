---
name: project-v3-e5b-sizing-2026-09-28
description: "v3 E5b 28.09 — реверты исполнителя в крах были в размере (close factor/пыль/лишний флеш), газе (OOG при 1.2M) и min_profit от модели, а НЕ в цене DEX; реплей 86→2 реверта; 3 флага"
metadata:
  node_type: memory
  type: project
  originSessionId: bf494dc0-1e23-407d-988e-96d2e78fea23
  modified: 2026-09-28T20:12:54.684Z
---

E5b (28.09.2026, код за флагами, прод ⬜ — общий деплой §10.5 ревью `2026-09-28_V3_ARBITRUM_FULL_REVIEW.md`).

🔺 Опровергнуто: E2c утверждал «78 `Too little received` — цена свопа в крах, не глубина». На деле главный корень — **лишний флеш-заём**: движок брал dtc больше, чем покрывает залог резерва (Aave гасит меньше), а контракт требует от свопа `amountOutMinimum = весь флеш + премия + min_profit`. Плюс `min_profit` = 10% от модельной прибыли, завышенной ~2×.

Три корня → три флага (`config.py`, дефолт «как было»):
- `ARB_CLOSE_FACTOR_V33` — `aave_close_factor.dust_safe_dtc_usd`: 50% от ВСЕГО долга (не резерва), «весь залог» или остаток ≥ $1000; старое «пыль → upgrade до 100%» при HF>0.95 Aave режет до 50% → MustNotLeaveDust (13/13 случаев, у всех залог резерва < долга). Partial при HF<0.95 в цепи не проверен — оставлен запрет.
- `ARB_GAS_LIMIT_LIQUIDATION=3000000` — «пустые» реверты = OOG, реальный газ крупных ликвидаций 1.2–2.7M.
- `ARB_PRECOMPUTE_QUOTE` — QuoterV2 одним multicall (9 долей), только breakdown (`quote_rpc=True`); inline снайпера — кэш 15 с. p50 с Ohio по тёплому соединению arb1 18.9 мс.

**Why:** стенд `scripts/market_replay.py --baseline` — достижимый рынок 01.06–28.09: реверты 86 ($3.6k) → 2 ($66), tx прошла бы 368 → 454, sim $21.1k → $25.8k, would_take→lost = 0.
**How to apply:** при деплое включать все три; «TLR» в следующий раз сначала проверять на dtc > залог/(1+бонус), а не на цену. Связано: [[project-v3-arbitrum-full-review-2026-09-28]], [[project-v3-e2b-market-replay-2026-09-28]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🎯 [v3 E5b 28.09: реверты в крах — размер (лишний флеш, close factor от резерва, пыль) + OOG 1.2M, НЕ цена DEX; реплей 86→2 реверта; флаги V33/GAS_LIMIT/PRECOMPUTE_QUOTE](project_v3_e5b_sizing_2026-09-28.md)
