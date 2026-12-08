---
name: feedback-work-on-master-only
description: С 30.10.2026 работаем только в master — ветки не создавать и не переключаться
metadata:
  type: feedback
---

30.10.2026 владелец слил всё (base/br15-cascade-0810 и остальные) в master, запушил на GitHub (dmytrozinoviev/lefl) и сказал: «не надо переключаться уже ни на какие ветки».

**Why:** ветки разошлись (master отставал на ~800 коммитов), владелец хочет одну линию истории, равную проду.
**How to apply:** коммитить прямо в master; checkout других веток и новые ветки/worktree не делать без прямой просьбы. Перекрывает [[feedback-research-commits-to-research-branch]] в части «текущая ветка» — текущая = master.

**22.11.2026 исключение (прямая просьба владельца):** движок `arb_engine_base` ведётся в ветке `arb-engine-base` (коммит после каждой сессии) → [[project-arb-engine-sessions]]. Прочие работы — по-прежнему master; слияние ветки в master — по слову владельца.

03.12.2026: ветка arb-engine-base впервые запушена на GitHub (dmytrozinoviev/lefl, приватный) → origin/arb-engine-base (71493f24). Владелец: «не лей в master» — пушить только ветку arb-engine-base; master на GitHub не трогать без явного слова. Перед пушем — скан непушенной истории на секреты (.env, ключи, мнемоники, токены TG, ключи RPC в URL).
