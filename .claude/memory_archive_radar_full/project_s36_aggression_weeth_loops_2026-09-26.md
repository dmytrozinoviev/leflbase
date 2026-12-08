---
name: project-s36-aggression-weeth-loops-2026-09-26
description: Режим агрессии v3 вооружён ≈2/3 времени неделями — e-mode петли weETH/WETH в ближней зоне фрагильности; профиль глобальный, min_profit $0→$0.50, kill switch 50→100
metadata:
  type: project
---

**26.09.2026, S36** (07_SESSION_PLAN §3.11). `[FRAGILITY] AGGRESSION … weETH 0.966` — не ложный лог,
агрессия реально включалась с ≥21.09 (раньше логов нет): ближняя зона weETH (HF 1.00–1.05) по прод-БД =
**103 петли weETH/WETH на $91.2M, прочего долга 0**. Потолок P2 #27 (600 с + кулдаун 300 с) → ≈2/3 времени.

Профиль глобальный (`get_profile()` без актива) — на ВСЕХ активах: min_profit **$0 → $0.50** (против
замысла: писался при дефолте $1; `MIN_PROFIT_USD=0.0`), дрейф 2%→5%, tx/тик 3→6, порог ревертов kill
switch 50→100. Денег не потеряно: 172k `low_profit` с 01.09 = 12 заёмщиков, вне агрессии их режет
`corr_ratio_gate`.

🔴 Правило «каскад судить по `[FRAGILITY] zone=`» было слепо к weETH: стартовый скан сеет `_prev_zone`
молча, строка только при смене зоны. Последняя `zone=stable` была про AAVE.

**Код `452e406b`:** A — честный лог (`started/capped/ended`, стартовые зоны); B —
`ARB_FRAGILITY_EXCLUDE_CORR` (пары одного семейства цен вне решения об агрессии; НЕ `CORRELATED_DEBT_SIDE` —
там WETH/WBTC); C — `ARB_AGGRESSION_MIN_PROFIT_ZERO`. B/C `false`. le-base — тот же дефект, трек R.
Связано: [[project-s20-split-measurement-2026-09-25]].
