---
name: project-proliv-fix-verification-2026-06-15
description: Результат верификации фиксов пролива 06-05 на 2026-06-15 — решена ли проблема пропусков в текущем коде
metadata: 
  node_type: memory
  type: project
  originSessionId: 4ae40e64-b0db-46f4-b31f-09149db05ded
---

Верификация «решена ли проблема пролива 06-05 в текущем коде» (2026-06-15).

**Метод:** серверная БД Ohio (`liquidation_engine_v3.db`) + 59 proliv-регрессий + decision-level replay 215 ревертов через текущий Gate 12 (`ratio_send = oracle_price_at_send/liq_price_at_send` vs `HF_EXECUTION_THRESHOLD=0.9997`).

**Результат:**
- Дискавери-половина (watchlist/опоздание): ✅ подтверждено данными — `watchlist_missed` $1.47M/день → ~$0 после 06-06.
- Premature-fire/revert-половина: **210/215 (97.7%) ревертов пролива покрыты текущим кодом.** 182 зарубил бы oracle-гейт напрямую; +28 в classes corr(9)/SVR-pending(19) с зелёными регрессиями; 5 — нередуцируемая гонка (HF-отскок, inclusion>0), не баг.
- 59/59 proliv-регрессий зелёные (test_corr_reverse_false_positive, test_svr_apply_fixes, test_corr_deep_verify, test_phase5_fixes).

**Оговорка:** с момента деплоя фиксов (коммиты 06-11..06-14) НЕ было настоящего пролива — боевой проверки на живом каскаде нет. execution_attempts замерла 06-12 03:44 (калм-рынок). svr_events/price_updates за 06-05 = 0 → полный ms-replay невозможен, бакеты corr/SVR опираются на тесты.

**Второй класс — `IN_DB_NOT_WATCHLISTED` (не-стрельба, CSV (1), 495 заёмщиков):** в БД = 303 watchlist_missed + 283 in_db_not_watchlisted (95% чинимых) + 18 collateral_not_whitelisted (структурный остаток, держится 1-4/день). Фикс-логика (crash_promotion_worker деплоен+wired main.py:480, CRASH_PROMOTION_ENABLED=True, HF_WATCHLIST 1.30→1.40) в коде ЕСТЬ. НО вердикт СЛАБЕЕ ревертов: replay невозможен (pipeline-state, позиции уже ликвидированы), before/after confounded тихим рынком (после 06-06 каскада не было: всего 1-8 ликв/день пыль). Недоказуемо до следующего пролива. Добавлены синтетические регрессии `tests/test_crash_promotion_worker.py` (9 passed; каскад 25 заёмщиков HF>1.40→обвал→20 промоутятся за проход). Связка proliv+crash = 81 passed.

Полный документ: `liquidation_engine_v3/docs/fixesfromdashboard/2026-06-15_VERIFICATION_PROLIV_FIXES_OFFLINE_REPLAY.md`. Связано с аудитом пролива `docs/2026-06-10_AUDIT_PROLIV_WHY_WE_MISS.md` и [[feedback-core-principle]].
