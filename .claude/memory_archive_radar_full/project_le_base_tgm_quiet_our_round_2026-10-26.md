---
name: project-le-base-tgm-quiet-our-round-2026-10-26
description: "le-base 26.10 TGM af8e20cf LIVE 08:23 — пуш «🎯 Наш раунд» глушится, если 0 ликвидаций, 0 наших, все цели отбиты цепью (hf_round_ge_1) и приз < $5; открыт вопрос — книга занижает HF ~1% (0x771bb542)"
metadata:
  node_type: memory
  type: project
  originSessionId: e4346381-3eac-468b-a5e0-80c8c39cbfe0
  modified: 2026-10-26T08:25:11.624Z
---

26.10 08:23:52 UTC выкачен TGM (`af8e20cf`, `config.py` + `workers/svr_shot.py`): TG «🎯 Наш раунд» не шлётся (в журнале `our_round … tg=muted`), если в N*…N*+1 ликвидаций 0, наших подписей 0, каждая цель отбита проверкой цепи (`live skip hf_round_ge_1` → `shot["hf_ok"]`) и приз < `SVR_SHOT_TG_ROUND_MUTE_USD` (деф. 5). Бэкап `backups/pre_TGM_20261026_082344/`. Откат: `SVR_SHOT_TG_ROUND_MUTE_USD=0` + restart.

**Why:** владелец получил 3 пустых пуша за 2 мин (tBTC/cbBTC раунды 11607–11609, пыль 0x771bb542 Morpho cbBTC/USDC, долг $27, приз ≈$1). Книга считала HF 1.0000/0.9978, цепь давала 1.0104 → 1.0092/1.0082; никто не ликвидировал — правильный отказ, а не пропуск. Владелец попросил «да сделай» на предложение глушить такие пуши.

**How to apply:** если владелец спросит «почему нет пуша по раунду» — смотреть `our_round … tg=muted` в журнале. Открыто (не разбирали): почему книга занижает HF этого заёмщика ≈1% (`anchor_alt` alt совпадает с цепью) — кандидат на следующий шаг, глушение только прячет симптом. Деталь — `.claude/VIRGINIA.md` запись 26.10 08:23. Связано: [[project-le-base-proliv-2410-rg-stall]].
