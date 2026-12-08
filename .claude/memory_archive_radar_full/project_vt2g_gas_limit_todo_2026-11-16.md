---
name: project-vt2g-gas-limit-todo-2026-11-16
description: "✅ VGE 01088006 LIVE на le-base 17.11 08:21 UTC (VT2G на паузе): лимит VT2G = estimateGas×1.2 при сборке + simulateV1 Liquidate; корень — 13k/тик в модели (факт 24–36k). ПРОБА РАЗОБРАНА 17.11: AERO запас ≥×1.29 (ужать ≤7–19%), cbETH 3/300 НЕДОБОР (Pancake $27–29k, est до 1.15× лимита) — нужен est на сборке, не константа; ⏳ решение владельца. Было: ПРОВЕРИТЬ газлимит VT2G (610–940k) форк-замером до правки — ужимать вслепую нельзя (OOG = платный ревёрт + стоп VT2G); реальный выигрыш +15–25% потолка, не 40%"
metadata:
  node_type: memory
  type: project
  originSessionId: 758c0d87-b9ad-419c-8ebd-bdd82e2a6945
  modified: 2026-11-16T20:54:41.285Z
---

⏳ Отложено владельцем 16.11 («с газ-лимитом позже разберемся») — напомнить, особенно перед снятием паузы VT2G (KEY_5 ≥ 0.2).

Факты 16.11: лимит VT2G = `plan_gas(1, legs, scaled=False)` = V6_GAS_BASE 500k + 60k + 1.3×ноги → 610–940k в логах `[VT2] placed`. Победители гонки transmit cbETH/AERO тратят ≈270k (медиана), но наш контракт V7 тяжелее (флеш + свопы): одиночки V7 — JitoSOL 446k, cbXRP 824k; старый путь AERO 362–372k. Значит запас лимита ≈×1.4–1.5, а не ×2.4 — моя прежняя оценка «+40% бесплатно» была ошибкой.

**Why:** баланс полосы держится под gasLimit × maxFee, поэтому лимит режет потолок ставки; но нехватка газа = посадка с ревёртом за полную ставку (≈$300 при 300 gwei) и стоп-файл VT2G.
**🔬 Проба ЗАПУЩЕНА 16.11 21:48 UTC** на Hetzner: `~/research/runs/vt2g_gas_20261116_2148/`, готово ≈17.11 07:50 UTC (TG). Метод без форка: долг позиции → HF 0.998 через stateDiff слота Morpho, оракул −0.1% (stub price()), calldata кодом движка (left=True + цена ETH для гонки ног — иначе роутер дробит на 4–8 свопов), eth_estimateGas + eth_simulateV1 (Liquidate в логах). Первые 30 замеров: лимиты 610–677k = прод, est 412–532k, est/лимит 0.68–0.79 → ужать можно лишь ≈10–20%; крупные ($10k+) — 2 ноги, лимит 1.06M, est 0.81M.

**How to apply:** было — форк-замер (anvil, подмена кода оракула рынка через anvil_setCode / stateOverride → одиночка V7 по текущим целям cbETH/AERO → gasUsed), затем отдельный параметр VT2G: лимит = замер × 1.2. Связано: [[project-vt2g-live-2026-11-16]], [[project-lane-balance-curve-2026-11-16]], [[feedback-anvil-fork-fills-disk]].


**✅ Итог пробы 17.11 (600 замеров, 326 позиций, все с Liquidate):**
- AERO (300): est/лимит p50 0.68, max 0.77; лимит/est min 1.29 → недобора нет; правило est×1.2 ужало бы лишь на 8% (min) … 23% (p50).
- cbETH (300): p50 0.74, но **3 недобора** (1%): долг $27.7–29.1k, маршрут pancake>uniswap + uniswap>uniswap, est 1.56–2.07M против лимита 1.50–1.80M (×1.04–1.15) → OOG, платный ревёрт. Остальные 20 Pancake-строк (≤$23k) — 0.69–0.84. Модель роутера (V5_GAS_PER_HOP pancake 130k + 13k/тик) недооценивает крупный Pancake-своп на ≈0.4M; причина (тики Pancake не читаются / проход битмапа) — не установлена, нужен debug_traceCall.
- Газ по маршрутам разный: 0.41M (1 нога uni) … 2.6M (4 ноги) → одна константа «замер×1.2» не годится; варианты: eth_estimateGas со stateOverride (stub оракула на пороге) при сборке VT2G → лимит est×1.2; быстрый страж — Pancake вне маршрутов VT2G или лимит ≥ est.
- Аномалия: 6 cbETH-позиций <$1k ($176–326) шли 4 ногами/8 хопами, est 1.4–1.56M, лимит 2.2–2.5M.
- used (simulateV1) ≈ 0.86–0.91 × est.

**✅ Сделано 17.11 — VGE `01088006` LIVE на le-base 08:21:18 UTC (бэкап `backups/pre_VGE_20261117_082100/`, .env не менялся; приёмка — первая посадка VT2G после снятия паузы: gasUsed/limit 0.7–0.85):** `vt2_transmit.g_gas_limit` — eth_simulateV1 (Liquidate Morpho, без BatchSkipped) → eth_estimateGas → лимит est × `VT2G_GAS_EST_MULT` 1.2; нет подтверждения — цель на паузу `VT2G_GAS_EST_NEG_TTL` 60 с; узлы бесключевые `VT2G_GAS_EST_RPCS`. Откат `VT2G_GAS_EST=0` → формула + страж `VT2G_AVOID_VENUES`=pancake. Тесты `tests/test_vt2g_gas_est_2026_11_17.py`; дымовой `scripts/vge_smoke.py` на Hetzner 12/12, 0.2–0.3 с.
**Корень:** `V5_GAS_PER_TICK_CROSS` 13k, а QuoterV2: Pancake ≈29–36k/тик (у всех 19 пулов Pancake lmPool → crossLmTick), Uniswap ≈24k; + скачки на пустых словах битмапа. ⏳ Перекалибровка константы трогает V6/LEFT — решение владельца. debug_traceCall на бесплатных узлах Base нет (drpc лимит, publicnode/base.org/blastapi отказ).
