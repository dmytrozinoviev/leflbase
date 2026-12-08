---
name: project-contested-market-audit-2026-07-19
description: "Разбор 11 не-Atlas ликвидаций за 30д (все = баги Gate 12s, починены 6cc5e266) + верификация kill switch под каскад"
metadata: 
  node_type: memory
  type: project
  originSessionId: fcebd225-94c1-4580-87fc-edc55c3cfb7e
---

**Аудит 2026-07-19 «почему мы не берём contested-рынок».** За 30 спокойных дней Aave-Arbitrum: 69 ликвидаций >$10, Atlas 58 ($10.8k), не-Atlas 11 ($1.5k), мы 0.

**Разбор всех 11:** НИ ОДИН не был отфильтрован по профиту (`would_be_filtered=0` у всех) и НИ ОДИН не был проигранной latency-гонкой (мы ни разу не выстрелили). 1× пыль not_discovered ($12), 9-10× заблокированы нашими же гейтами: `GATE12_oracle(oracle_not_ready)` ×2 (вкл. крупный WBTC/USDC $997 gross / $645 est) и `GATE12s_svr(svr_price_not_applied)` ×6-7. Все — WBTC-пары, кластер 2026-06-24→06-26 03:02, суммарно ~$980 est. **Всё это уже было разобрано и починено в тот же день**: коммит `6cc5e266` (06-26 10:50) «Gate 12s — 3 бага»: (1) bootstrap-окно 30-60s блокировало все SVR-активы после рестарта; (2) LST не сидировались; (3) SecondaryRoundIdUpdated через getLogs с лагом 0.5s vs WS конкурента <10ms (кейс $997, конкурент 0xe76c95ba). ⚠️ После фикса contested-событий не было вообще (рынок тихий) — фикс в бою не перепроверен; при следующей WBTC-волне смотреть Gate 12s skip'ы.

**Kill switch под каскад competitor-ревертов — БЕЗОПАСЕН (проверено по коду `core/kill_switch.py` + `db.get_consecutive_reverts`):** страх «10 ревертов → pause» устарел. Сейчас: MAX_CONSECUTIVE_REVERTS=**50** (в каскаде ×2=100 через aggression_state), и это **soft-pause 5 мин** с авторезюмом, не hard stop. Проигранные гонки классифицируются not_liquidatable → не считаются И сбрасывают серию; daily loss $500 считает только технический лосс (not_liquidatable/competitor исключены), тоже soft-pause. Hard KILL_EVENT — только ручной /stop_engine. Data-path жив: снайперские реверты пишутся в executions (фантом 07-18 там). Серия проигранных гонок в каскаде движок НЕ остановит.
