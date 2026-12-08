---
name: project-mw-lite-plan-deferred-2026-11-20
description: "🔴 20.11 13:13 MW-LITE+MW-RL LIVE: MVT → MoonwellLiteLiquidator 0x5BD69144 (газ = победители), ноги MVT/MCV по ставке гонки; MCV на V6 (MW_CV_LITE=0 — отказ лайта 873k vs 350k); ⏳ приёмка по событию"
metadata:
  type: project
---

План и итоги: `liquidation_engine_core/docs/PLAN_2026-11-20_MOONWELL_LITE.md` § 7. Коммит `1bd76d3a` (не выложен, контракт не задеплоен).

Трасса (callTracer на base.drpc.org работает): наш платный 14.11 `0x2292aea9` 2.92M = предпроверка 0.37M + обёртка 0.81M + **8 свопов 1.66M**; победитель того же размера 1.68M (1 нога 0.52M). Главное — маршрут: MVT/MCV звали best_plan без leg_gwei (реактивный платный уже имел MW-RQ2).

Сделано: `MoonwellLiteLiquidator` (без accrue/getAccountLiquidity, стражи V4/V5, try/catch → Skipped, маршрут bytes, события V6); форк P2 1.69M / VVV 1.81M / сухой кэш 1.20M = газ победителей; P1 V6 4 ноги 2.92M → лайт 1 нога 1.86M (профит −11%). Движок: MW-RL `MW_VT_LEG_RACE`/`MW_CV_LEG_RACE`=1 (действует и на V6), MW-LITE за `MOONWELL_LITE_ENABLED`=0.

**Why:** газ режет потолок ставки условной tx (лимит × maxFee ≤ баланс полосы).
**LIVE 20.11 13:13 UTC** (коммиты 1bd76d3a, fc7b6e9d, доки 41478693): контракт 0x5BD691446fc6272961A06f2fD7b6c9E803550FD2, операторы KEY_2/KEY_1/MCV ×3; `.env` MOONWELL_LITE_ADDRESS + MOONWELL_LITE_ENABLED=1; бэкап backups/pre_MWLITE_20261120_131255/.
**How to apply:** приёмка по событию `[MVT] landed … ·lite gas=…` и `[MVT] race legs … use=1`; откат MOONWELL_LITE_ENABLED=0. MCV на лайт (`MW_CV_LITE=1`) — только после первых посадок MCV, если отказов «здорова к посадке» мало. См. [[project-lite-live-2026-11-17]].
