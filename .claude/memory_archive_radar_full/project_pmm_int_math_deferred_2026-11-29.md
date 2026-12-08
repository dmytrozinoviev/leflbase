---
name: project-pmm-int-math-deferred-2026-11-29
description: Отложено владельцем 29.11 — замена Decimal на целую математику в engine/pmm_curve.py (ускорение треугольников); план в D29 §16
metadata:
  node_type: memory
  type: project
  originSessionId: 9b036f45-666d-4408-ae46-73521547f423
  modified: 2026-11-29T19:29:17.575Z
---

29.11 владелец: «пока отложим, но сохраним». Замена `Decimal` (prec 80, `sqrt` ≈ 8 мкс) в `arb_engine_base/engine/pmm_curve.py` на целые с фиксированной точкой + `math.isqrt`. Оценка (без замера): модель треугольников −30–40%, слой A −15–20%. mypyc перед этим замерен — 0% (длинные целые Q96), D29 §15.

**Why:** после переезда на c5.large это главный бесплатный рычаг скорости треугольников; риск — точность (Float128 на цепи, совпадение до wei эмпирическое; `after_swap` → предикат слота x может тихо гасить ордера), для денег — только газ ревёртов.

**How to apply:** когда вернёмся — читать `arb_engine_base/docs/sessions/D29_2026-11-29.md` §16 (план 5 шагов: флаг, фикстура pmm_swaps_s2, случайные точки + eth_call simSwap, дамп ордеров побайтно, тень сутки в бою). Строка в `docs/09_OPEN_THREADS.md`. Связано: [[project-day-review-2026-11-29]], [[project-migration-c-large-2026-11-29]].
