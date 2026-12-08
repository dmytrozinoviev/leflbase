---
name: feedback-core-principle
description: "Основной принцип работы бота — ничего не пропустить, иметь только свежие данные, стрелять первыми и точно"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 3844f95c-3174-450f-b894-378e03b04073
---

Ничего не пропускать, иметь только свежие позиции с фактической ценой, быть самыми первыми и самыми точными в наших выстрелах — и как следствие, брать успешно ликвидации.

**Why:** Это главный принцип архитектуры и аудита. Любое решение, код, гейт, конфиг — проверяется по этому принципу.

**How to apply:**
- Свежесть (freshness): liq_price_updated_at, presign TTL, precompute age, oracle confirmation — всё должно быть актуальным на момент fire
- Точность (accuracy): oracle-confirmed price, liq_price formula E-Mode-aware, debt drift guard, corr_ratio_liq — цена должна отражать реальный on-chain state
- Первыми (speed): gate chain < 2ms, presigned TX, Gattaca EL T≈2ms, Phase 0 PRE_EVENT_FIRE (same block as oracle)
- Ничего не пропустить (coverage): все тиры refresh (HOT/MAINTAINED/OBSERVATION), attack_refresh, watchlist, near_cascade_monitor, interest_accrual_scanner

Related: [[project-v3-deploy-2026-06-03]], [[feedback-v2-frozen]]
