---
name: project-next-session-after-rp1-2026-12-01
description: START HERE after 01.12 — R-plain digs summary (RP1): reactive closed, CEX-lead mode live with guards, open questions for next session
metadata:
  type: project
---
**Итог сессии 30.11–01.12 → `arb_engine_base/docs/sessions/RP1_2026-12-01.md` (читать первым по R-plain).**

Состояние (01.12 17:47 UTC, выкладка 948d3588):
- R-plain: реактивный ⛔ (≈1%); **режим «по бирже» в бою** — Coinbase → прогноз 0x72ab38 → выстрел за триггером CEX-DEX;
  порог 2.0 bp, post 2.0, чаевые 0.09 (в момент движения биржи приём по чаевым: b+3 вместо b+6), min ожидание $0.15,
  быстрые ноги в циклах (exclude_legs []); 12:58–17:41: 184 tx / 4 сд. / +$0.33.
- Слой A: война ставок на всех маршрутах, пыль всегда вкл, A/B газа продлён, регулятор заморожен; settle0 0.2.
- Учёт: без 4 узлов без getBlockReceipts; тяжёлые разборы — НЕ с боевого IP.

Владелец: «надо продолжать искать, но в новой сессии» — направления (RP1 §4): порядок tx внутри блока у 0x83e96705
(площадки owner 0x94e4ae6b идут за биржей 86–90% — переходный момент?), мейкер 0x94e4ae6b и его источник цены, двуногие
циклы R-plain, ликвидации Morpho в учёте, сутки данных «по бирже» с min $0.15 → держать или выкл.
**How to apply:** начать с RP1 §1 (что в бою) и §4 (открытые вопросы); цифры проверять заново (рынок меняется).
Связано: [[project-layer-rplain-2026-11-30]], [[project-layer-a-ab-result-2026-12-01]], [[feedback-no-heavy-research-on-prod-ip]].
