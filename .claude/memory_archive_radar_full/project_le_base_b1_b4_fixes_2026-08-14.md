---
name: project-le-base-b1-b4-fixes-2026-08-14
description: "le-base — блокеры файра B1-B4 закрыты (repaid через inv_lif, calldata по confirm, кап по глубине пула, deadline); DRY_RUN всё ещё true из-за C1/C2/C3"
metadata: 
  node_type: memory
  type: project
  originSessionId: ea029a7a-618c-4beb-b1d8-7535039eb3f0
  modified: 2026-08-14T10:38:09.215Z
---

2026-08-14, коммит `f177e555`. Закрыты B1, B2, B3(а+б), B4 из `liquidation_engine_base/docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md` (чек-лист в файле обновлён галочками).

- **B1** — `morpho_adapter.inv_lif_wad()`: `repaid = seized_quoted / LIF`, а не `× lltv`. Было бы revert на КАЖДОМ файре.
- **B2** — буфер flash 1% → 0.30% (`MORPHO_FLASH_BUFFER_BPS`); `confirm_liquidatable()` вернул третьим элементом свежее `{oracle_price, collateral_raw, borrow_raw}`, confirm идёт ДО сборки calldata, гейт пересобирает calldata и перепроверяет прибыльность на подтверждённом состоянии.
- **B3а/б** — `config.route_liquidity_usd()` + `UNISWAP_POOL_LIQUIDITY_USD` (статическая, намеренно: живой `get_pool_tvl()` завышает и снял бы кап); кап `MORPHO_MAX_POOL_IMPACT_PCT=0.5%` TVL → частичная ликвидация. `estimate_net_profit_usd()` = net по реальному размеру (закрыл и D3).
- **B4** — свой `MORPHO_TX_DEADLINE_SEC=120` (общий 30 = TTL precalldata → EXPIRED).

**Потолок одного файра после капа:** WETH/USDC $49.5k, cbBTC/USDC $41.8k, USDe/USDC $5k, wstETH/WETH $486, cbETH/WETH $174 — LST-хвост на UniV3 практически неберущийся, это посчитанная цена отсутствия Aerodrome (B3в, требует редеплоя).

🔴 **`SNIPER_DRY_RUN` остаётся `true`**: живы C1 (газ-стратегия — легаси type-0, потолок ставки $2.5), C2 (confirm на base.org + блокирует event loop), C3 (t3.micro throttled). См. [[project-le-base-review-fixplan-2026-08-14]].

Урок про тесты: `tests/test_morpho_calldata.py` и секция D `test_morpho_hardening.py` пересчитывали ту же формулу, что и код → были зелёными при полностью нерабочем движке. Переписаны так, чтобы ожидание бралось из независимого `_bonus_from_lltv`.
