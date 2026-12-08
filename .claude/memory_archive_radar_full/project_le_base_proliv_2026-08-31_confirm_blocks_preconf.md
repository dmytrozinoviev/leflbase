---
name: project-le-base-proliv-2026-08-31-confirm-blocks-preconf
description: Пролив 30/31.08 на le-base — $5,120 премии, 0 взято; confirm на latest структурно убивает preconf-фору; полный разбор + план правок F1-F6 ждёт следующей сессии
metadata:
  type: project
---

Ночь 2026-08-30 22:00 — 08-31 01:30 UTC: 71 ликвидация Morpho на Base, **$5,120 премии, взято 0**.
Из $5,103 адресуемого **$4,903 (49 позиций) движок увидел, довёл до гейта и сам отсёк**
на `MORPHO_CONFIRM / onchain_hf_ge_1`. Сделали 2 выстрела по пыли — `executions` id=1 и 2,
**первые исполнения в истории le-base**, оба revert `position is healthy` (опоздали на 1-2 блока).

**Полный разбор:** `liquidation_engine_base/docs/fixes/2026-08-31_PROLIV_CBXRP_CONFIRM_BLOCKS_PRECONF.md`
(546 строк, §9 = план правок F1-F6 + R1/R2, §10 = контрольные метрики до/после).

**Корень:** `confirm_liquidatable` (`services/morpho_positions_fetcher.py:860`) делает `eth_call`
БЕЗ block-параметра → `latest`, где transmit ещё не приземлился. preconf-фид даёт `hf_model`<1,
confirm на старой цене даёт `hf_onchain`>1 → fail-closed skip → кандидат выбрасывается навсегда.
Доказательство что это не ошибка HF: дельта `hf_onchain − hf_model` КОНСТАНТНА внутри рынка
(все 7 cbXRP ровно +0.0053). Победители заходят в ТОТ ЖЕ блок, что и transmit
(блок 50672153: AnswerUpdated idx 1633, конкурент idx 2582), порядок на Base — FIFO по приходу,
не по priority fee (transmit 0.0015 gwei стоит РАНЬШЕ конкурента с 0.067).
Плюс: `SNIPER_FAST` phase1 для Morpho мёртв на 100% (303 события → 303 `no_candidates`),
обход кандидатов в `sniper_loop.py:362` последовательный при confirm 301 мс.

**Why:** это не «медленно», а взаимоисключение двух наших же решений — пока confirm стоит
на `latest`, preconf-фора не превратится в выстрел НИКОГДА, и любые ускорения бесполезны.

**How to apply:** следующая сессия начинается с §9 того документа, порядок строгий — F1 (confirm
на pending/state-override) первым, без него F2-F5 денег не дают. Сервер, ставка газа и пороги
верификации к промахам отношения НЕ имеют (§7, проверено: CPUCreditBalance=288 всю ночь,
наш prio 0.051/0.137 gwei был в рынке, попали на idx 37/51 блока).
Связано: [[project-le-base-fixes-2026-08-28]], [[project-le-base-proliv-2026-08-28-cbada]],
[[project-le-base-execution-review-2026-08-21]], [[feedback-remind-enable-morpho-rbf]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [le-base 30/31.08: $5,120 премии мимо — confirm на `latest` структурно убивал preconf-фору](project_le_base_proliv_2026-08-31_confirm_blocks_preconf.md)
