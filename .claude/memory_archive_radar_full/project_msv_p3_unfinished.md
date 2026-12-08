---
name: project-msv-p3-unfinished
description: 🟡 НЕДОДЕЛКА — MSV P3 (живая стоящая пачка Morpho на R+1, cbBTC) отложен владельцем 08.11; тень LIVE, не блокер
metadata:
  type: project
---
MSV — стоящая условная пачка **Morpho** (не Moonwell — там MVT) на раунд R+1: условия разлок R+1 ∧ answer(R+1) < порог ∧ block ≤ ub, лестница ≈64 цели кусками по 8. План `.claude/MORPHO_STANDING_R1_PLAN.md`.
Сделано 08.11: P0 (раскладка Dual (0xD,17) cbBTC), P1 (реплей 14506: ≤64 ≈$13.4k), P2 тень `4c9002a5` (`MSV_MODE=shadow`, строка `[MSV] shadow`).
**Не сделано (P3):** код живого режима по образцу `workers/mw_vt.py` + полоса владельца (новый ключ, `setOperator` на V6 0x27c5fA31 от owner, ≈0.10 ETH).
**Why:** cbBTC разлок Atlas бывает в блоке transmit+1 — реактивная VT6 не успевает; это доп. доход, основной путь VT6 работает без него.
**How to apply:** владелец сказал «сделаем позже» — напоминать при разговоре о новых деньгах/полосах; перед P3 посмотреть накопленные `[MSV] shadow`. См. [[project-vtr2-lanes-2026-11-08]].
