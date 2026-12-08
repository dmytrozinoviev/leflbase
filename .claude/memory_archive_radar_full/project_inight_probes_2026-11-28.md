---
name: project-inight-probes-2026-11-28
description: "Ночь 27→28.11 пробы I1/I3/I4/I5/I7/I12 (+S24) — новых атомарных рынков нет; деньги в ликвидациях Morpho cbETH за фидом (le-base), CEX-DEX/RFQ, проливах"
metadata:
  node_type: memory
  type: project
  originSessionId: 2702ed5d-bfe9-4843-ad11-22eddc4677fe
  modified: 2026-11-28T07:04:59.661Z
---

Итог (arb_engine_base/docs/sessions/INIGHT_2026-11-28.md, коммит d44db2d7; каталог docs/12_STRATEGY_IDEAS.md):
I1 UniswapX ⛔ открытым заполнителем (≈$90/сут; DutchV3 $2.5M/сут, 70% у RFQ-мейкера 0x225a38bc), I3 ⛔ как арб, I4 PSM3 ⛔ $10/сут,
I5 LST 💡 $25–60/сут, I7 эпоха ⛔, I12 запуски ⛔ $3/сут (снайпинг). I19 акции ⛔ ≈$7/сут (45.9k кандидатов из 150k; досбор до 120k — resume_i19.sh 120000, на вывод не влияет).

**Деньги нашлись:** ликвидации Morpho cbETH/USDC 0x0ca10126 сразу за фидом CBETH/USD — $11k чистыми за 20–27.11, 95% в пролив
20–21.11; ставки 700–5 000 gwei, 57% премии секвенсеру (0xe32997ff, 0x463abec5). Сверка I3b (14a1bd04): le-base 0 взятий,
0 исполненных попыток; тот же рынок — BR21 25.10 (тогда ставка ≈1 gwei против 1–25) [[project-le-base-full-deploy-2026-08-14]].

**Why:** владелец не верил, что арб-рынок мал; ночь подтвердила — рядом с ядром только десятки $/сут.
**How to apply:** ⏭ le-base: проверить на сервере ордера на заёмщиков из data/inight/i3b_lebase.json и политику ставки (долей премии); I14 CEX-DEX/RFQ — решение владельца;
I8 проливы — резерв. Фильтр арба для проб — research/inight/common.arb_flows (tx.value, цикл, unwrap WETH не прибыль).
