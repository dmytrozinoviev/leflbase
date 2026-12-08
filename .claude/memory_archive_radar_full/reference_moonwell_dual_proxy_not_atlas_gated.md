---
name: reference-moonwell-dual-proxy-not-atlas-gated
description: "Moonwell WETH/cbBTC/cbXRP — новые обёртки на быстром прокси Dual: цена раунда видна в T+0, Atlas не нужен; платный разлок с T+0, бесплатно T+50 (10 с)"
metadata:
  node_type: memory
  type: reference
  originSessionId: 5e312825-43c5-46bc-919b-130d934c7974
  modified: 2026-11-06T19:03:54.116Z
---

Проверено по цепи 06.11.2026: обёртки Moonwell сменились (WETH `0x8109f724`, cbBTC `0x1b7b50d7`, cbXRP `0xb6af8c9a`;
старые из доков 19.10 — `0x57da741a|0xfea70a74|0xe5c91119`). Их priceFeed — прокси (WETH `0x50015f8b`, cbXRP `0x281f1d23`)
поверх DualAggregator, но прокси отдаёт новый раунд **в блоке transmit T+0** (WETH 12331, cbXRP 2302 — до разлока Atlas).
Обёртка: maxRoundDelay 10 → бесплатно ≈T+50 блоков; платный разлок (`updatePriceEarlyAndLiquidate`) — с T+0.
Конкурент cbXRP 2302 взял платно в T+2 (`0xf34707e5`, tip 0.17), Atlas разлокал в T+12.

Следствие: в коде `moonwell_feeds` класс `dual_wrapper` (по typeAndVersion агрегатора) ошибочно ведёт к логике
«ждём разлока Atlas» (MW-PAID-D держит платный до разлока/cutoff), а VT2 Moonwell перебирает только `ocr2_wrapper`.
Ревью Moonwell vs Morpho 06.11 — см. [[project-base-denim-2026-11-05]], [[project-vta-atlas-leftovers-2026-11-06]].
