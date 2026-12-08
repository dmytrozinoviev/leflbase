---
name: project-mw-ocr2-early-racelegs-2026-11-20
description: 20.11 15:29 UTC MW-E1/E2 LIVE — ocr2 шлёт на 0.2 с раньше (если Skipped в N*-1 ≤ $3) + ноги по ставке гонки; повод — AERO проигрыш 0x5ac9bc14
metadata:
  node_type: memory
  type: project
  originSessionId: 62d9333b-be53-45ba-bacc-9a2cff6bef90
  modified: 2026-11-20T15:30:50.019Z
---

20.11 15:29 UTC LIVE `d213015a` (полный rsync, вместе с V5E `4747a7ce` другой сессии): путь 1 Moonwell (ocr2).

- Повод: AERO 0xe30646c5 N*=59985392 $17 — мы N*+1 #3 (3.08 gwei, 2.31M газа, 4 ноги), `0x5ac9bc14` N*+0 #2 (4.84 gwei, 1.39M). В $ ставки равны (~$12), проиграли по gwei из‑за тяжёлого плана + опоздали на блок (−0.30 с даёт N*+1; 4 раза с 06.11). Тот же конкурент побил нас 13.11.
- E1 `MOONWELL_OCR2_EARLY_SEC=0.2`, только если посадка в N*−1 (Skipped, `MOONWELL_SKIP_GAS` 500k × (база+tip)) ≤ `MOONWELL_EARLY_MAX_SKIP_USD`=3; иначе −0.30.
- E2 `MOONWELL_OCR2_RACE_LEGS=1` — race_legs для ocr2, потеря оценки ≤10%.
- Приёмка по событию: `[MW_SHOT] live signed ocr2 … early=-0.20s skip≈$` и `verify … мы: @N*+0`. Откат — флаги в 0.

**Why:** владелец: «делаем оба, но чтоб не выносило при реверте на большие деньги».
**How to apply:** при разборе проигрышей ocr2 смотреть early/skip в логе; если N*−1 Skipped частые — уменьшить EARLY_SEC. Открытый риск (не правили): любой проигрыш гонки = 480k газа × tip ≈15% оценки (при tip 0.7) — на крупной цели десятки $. См. [[project-mw-lite-plan-deferred-2026-11-20]].
