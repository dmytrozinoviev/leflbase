---
name: project-p8-across-relayer-2026-10-28
description: P8 релейер Across ❌ 28.10 — на $1 000 ≤ $4.4/сут при 100% загрузке; P5 закрыт (S6); очередь new_directions исчерпана
metadata:
  node_type: memory
  type: project
  originSessionId: d1cee05f-46c7-416d-9ba5-3db26c24a46f
  modified: 2026-10-28T15:15:10.815Z
---

28.10.2026: замер 1 P8 (Across, 7 сут, `new_directions/p8_bridge_relayer/scripts/p8_across.py`, прогон Hetzner `nd_p8_20261028_1508`) → ❌.
Открытый рынок fill ≤ $1k ≈ $310/сут чистыми на 35 релейеров, маржа 1.7 bps; возврат капитала ≈ 0.9 ч (бандл 31 мин + оспаривание 30 мин) → оборот 26×/сут → на $1 000 ≤ $4.4/сут. Весь рынок ≈ $6k/сут, лидер 52% на $14.7M/сут оборота. Эксклюзивный релейер (18 адресов) берёт 35% fill.
В тот же день P5 закрыт итогом hyperarb_paper S6 (решение владельца); «стать серчером» не берём.

**Why:** после P1–P8 очередь `new_directions` в рамке «капитал ≤ $1 000, без продукта» исчерпана (осталось P7 ниже G7 и отложенные X2–X4).
**How to apply:** не предлагать заново Across/интент-релейеров на малом капитале; следующий шаг — решение владельца: менять рамку (капитал) или фокус на ликвидациях (Denim 05.11, испытательный срок Arbitrum до 30.11). Индексер Across: `indexer.api.across.to/deposits`, пагинация `originChainId`+`endBlock` (skip > ~2k пусто); publicnode Ethereum без токена — только ~сутки логов.

Связано: [[project-hyperarb-paper-s4-2026-10-27]], [[project-s8-atomic-arb-base-arb-2026-10-28]], [[feedback-no-1000-capital-new-directions]]
