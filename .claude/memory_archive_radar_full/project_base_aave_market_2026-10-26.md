---
name: project-base-aave-market-2026-10-26
description: "Aave v3 Base замерен 26.10 (A1–A3) — после SVR 29.03 открыто ≈$4.7k/мес комками, Atlas 89% при биде 90%; le-base под Aave не расширяем; триггер пересмотра"
metadata:
  node_type: memory
  type: project
  originSessionId: 1b1987ad-28f8-4fff-89b6-4d845ba7f051
  modified: 2026-10-26T10:59:48.722Z
---

Aave v3 Base: первый полный замер 26.10.2026 (`liquidator_market_analysis/base/aave_v3/README.md`, коммит 091cd3ab). Решение: **le-base под Aave не расширяем**.

- До SVR (до 28.03.2026) открытому сегменту доставалось 86% ($257k/мес, все крахи года). С 29.03 (первый разлок Atlas в ликвидации Aave) — 11%: $32.7k за 210 сут, 90% в 04–06.06 (бэкран разлока, гонка ставок) и 19.08 (cutoff, дешёвый priority).
- Atlas после SVR: бид 90.4% премии, в 516 из 536 tx один solverOp. Все залоги через DualAggregator (SVR).
- Книга: 59k живых, долг $338M, удар −20% ≈ $468k премии (сейчас ≈90% этого уйдёт Atlas).
- В августе Aave выключили 12.08 (`edb1d2c4`) по формуле «Morpho первым», не из-за Atlas. В PRECHECK 03.08 «бид 8.6%» — ошибка единиц (там gross = долг, а не премия).

**Why:** сегменты (cutoff, бэкран разлока) те же, что на Morpho, где у le-base 0 взятий; доля 10–30% дала бы $6–17k/год, почти всё за 1–2 дня, при цене 1–2 недели работы (Aave-путь le-base на Base ни разу не запускался).
**How to apply:** пересмотреть после ≥3 подтверждённых взятий le-base в сегментах cutoff/бэкран на Morpho/Moonwell: повторить `base_aave_market.py --days 90`. Побочная идея: солвер Atlas на Base (≈9% премии до свопа против 2.1% на Arbitrum) — не замерено. См. [[project-morpho-base-review-2026-10-22]], [[project-arbitrum-svr-cutoff-s0-2026-10-25]].
