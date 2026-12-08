---
name: project-tri-own-process-conditional-2026-11-29
description: По условию (29.11) — треугольники в отдельный процесс (GIL) делать только если в пролив на arb-c-large сторож часто на ступени 2; план D29 §17
metadata:
  node_type: memory
  type: project
  originSessionId: 9b036f45-666d-4408-ae46-73521547f423
  modified: 2026-11-29T19:30:50.796Z
---

29.11 владелец попросил сохранить. Треугольники (`engine/tri.py` из `engine/orders.py`) — в свой процесс со своей копией зеркала и своей долей ключей фермы, по образцу `LedgerProc`. Последний большой рычаг по GIL, но крупная переделка `orders.py` (ферма/nonce, квоты, сторож, авто-вывод, TG /tri) с риском.

**Why:** после переезда на c5.large (×1.6) и ускорений tri (−43%) нужда не доказана; делать только по факту перегрузки.

**How to apply:** после первого пролива на `arb-c-large` смотреть `status.json` → `overload` (`enter_l2`, `blocks_l2`, `max_lag`, `max_emit_ms`) и лог `[overload] ступень`. Ступень 2 часто (≈ ≥ 10% блоков пролива или повторные входы) → предложить владельцу план из `arb_engine_base/docs/sessions/D29_2026-11-29.md` §17; редко → не делать. Альтернативы дешевле — c8g или [[project-pmm-int-math-deferred-2026-11-29]].
