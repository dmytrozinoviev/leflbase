---
name: project-v3-l10-targets-path-dead-2026-10-02
description: "L10 02.10 — путь SNIPER TARGETS v3 не находил ни одной цели (регистр адреса); фикс 1387fd5d за флагом ARB_L10_STUCK_INDEX, стенд 87→92/93"
metadata:
  node_type: memory
  type: project
  originSessionId: c8158402-e3a9-4dbe-af29-8236168f8634
  modified: 2026-10-02T11:14:30.655Z
---

L10 (ревью раунд 6 §3.10/§4.12), 2026-10-02. `cache/sniper_targets` хранит адрес lower(), вотчлист — checksum →
`_sniper_target_candidates` молча не находил ни одной цели (с 03.06). Мёртвыми были sweeper FIX-2.1, same-asset, предиктивный арм;
на проде 0 попыток same-asset с 05.06. Плюс стейбл/стейбл пары (USDT/USDC с волатильной ногой) не замерялись seed-циклом.

Код `1387fd5d`, флаг `ARB_L10_STUCK_INDEX` (off). Стенд CAS200 (CASN10, логи ~/drill_l3/logs_CASN10): 87→92/93, 5 стейбловых целей
за 0.6–2.7 с. Деньги реплея 01.06–30.09 — $544 (потолок реплея был завышен на них). weETH/DAI 0xb8eD — глубина пула → L8.

**Why:** реплей (`market_replay.py`) берёт пару ликвидатора, а не пару индекса движка — такие дыры он не видит
(`scripts/l10_index_pair_replay.py` показывает класс индекса).
**How to apply:** код — окно 2a (флаг off, смотреть `[SNIPER] targets/60s case_miss`), флаг — окно 3. Риск: sweeper + sim fail-open дал
1 реверт swap_oog на стенде. Связано: [[project-v3-review-round6-2026-10-01]], [[feedback-enabled-feature-must-produce-rows]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🔴 [L10 02.10: путь SNIPER TARGETS мёртв (регистр адреса) — фикс 1387fd5d флаг ARB_L10_STUCK_INDEX off; код окно 2a, флаг окно 3](project_v3_l10_targets_path_dead_2026-10-02.md)
