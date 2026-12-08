---
name: project-audit-proliv-2026-06-05
description: "Аудит пролива 2026-06-05 (5 из 943 ликвидаций) — причины, латентные баги, план S1-S7"
metadata: 
  node_type: memory
  type: project
  originSessionId: 3a227f4f-e943-4ca8-8c23-f62a1e2c0a29
---

Полный аудит: `liquidation_engine_v3/docs/2026-06-10_AUDIT_PROLIV_WHY_WE_MISS.md` (3 агента, 2026-06-10).

Ключевое: скорость и покрытие пар — НЕ проблема (гонка проиграна на $26k из $315k). Главные потери:
1. Нет slow-sweeper режима для on-chain подтверждённых HF<1 (73% рынка берётся на Δ≥6) — ~$133k; ws_lead_hard_block 57.7k скипов глушил всё утро (мёртвый HTTP-confirm 4ч до рестарта).
2. 86% ревертов — inclusion<0 (медиана −403ms, стрельба до оракула) → NOT_LIQ_BLOCK самоотравление.
3. Watchlist не успевает за обвалом (~$138k) — нужен crash-mode bulk-промоушен.
4. Латентные баги batch path (C1-C4: corr USD-gate обход Gate 11, нет Gate 9, claim-leak, бан primary) — выстрелят на следующем проливе.
5. Операционка: Kairos standard mode, оператор 0x8cB24baB без ETH 10ч, 429 на receipt path, 6 crash/OOM в час дампа, stale presigned maxFee.

План фиксов (5 фаз) — ЧАСТЬ VI документа. НЕ делать: Timeboost биды ($9.4k рынка), LUSD fix ($449), dust-пороги ($388).

**Фаза 0 (проверки) выполнена 2026-06-10:** kill switch НЕ срабатывал; ws_lead root cause = BUG-WS_LEAD_LST (починен 06-05); рестарты = деплои, не OOM; broadcast чёрная дыра ПОДТВЕРЖДЕНА (FIRST_COMPLETED cancel + Gattaca standard mode → 41% fires испарились).
**Фаза 1 (P0) выполнена 2026-06-10, код локально, деплой pending:** 1.10 drain broadcast, 1.1-1.4 batch фиксы, 1.5 ws_lead watchdog, 1.6 RPC_RECEIPT (env на сервере добавлен), 1.7 operator balance check, 1.8 GAS_FIRE_HEADROOM. Бонус: tg.notifier не имел send_admin/send — алерты молча падали, переведены на send_direct. ⚠ Оператор 0x8cB24baBFD6A...9019 = 0.00069 ETH — пополнить. Осталось: Фазы 2-5.
