---
name: project-fork-2398-vts2-gas-unfinished
description: "✅ 10.11 форк cbXRP 2398 досчитан: V6 ревертил ProfitTooLow (seized не ограничен глубиной роутера), GLS ×0.8 — нехватка газа → исправлено CAP7/V7 LIVE 10.11 05:46"
metadata:
  type: project
---

Форк cbXRP 2398 (блок 55160612, после metacall Atlas) — итог в `liquidation_engine_base/scripts/fork_2398/README.md`, коммит 8e09d379.
- VTS2 5 целей ($140–147k долга): ❌ `ProfitTooLow` (свап вернул $19.6–30k) — контракт V6 ликвидирует цели целиком,
  `_build_plans` игнорирует `split["seized"]` (роутер выгодно продаёт ≈11.5k cbXRP из 154k). Затрагивает ВСЕ пачки V6.
- Одна цель 51D2 ($10.4k, 4 ноги): при GLS ×0.8 нехватка газа (estimate 1.20 лимита); при ×1.0 ✅ профит $1,091, gasUsed 0.88 формулы.
- ✅ Исправлено и LIVE 10.11 05:46 — [[project-cap7-v7-contract-live-2026-11-10]] (контракт V7, газ ног ×1.3); форк с V7: A $1,130, B $1,051.
- Форк через локальный round-robin прокси `scripts/fork_2398/rr_proxy.py` по 6 бесплатным архивным узлам — тики читаются без обрывов.

**Why:** в крупном раунде (провал Atlas) пачка V6 ревертит за наш газ (~$225–440 по 108 gwei) вместо частичного взятия.
**How to apply:** при правке v6_batch планировщика — проверять на этом форке (сценарии A/B, `FORK_BORROWERS`, `V6_GAS_LIMIT_SCALE`). См. [[project-review-chain-block-2026-11-09]].
