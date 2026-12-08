---
name: project-atlas-solver-live-2026-11-14
description: Солвер Atlas LIVE 14.11 11:32 UTC — контракт 0xE4b63443, сервис atlas-solver, подписанты KEY_3/KEY_4 с бондом 0.175 ETH каждый; полосы V6/LEFT/gov без газа
metadata:
  type: project
---

14.11.2026 11:32 UTC — боевой солвер Atlas на Base (детали — `.claude/ATLAS_SOLVER_STRATEGY.md` §9, `.claude/MORPHO_PATHS.md` верх).
- Контракт `0xE4b63443f9a013aEb0b136d5ed48e1480cAD8140` (owner 0x567E), сервис `atlas-solver` на le-base-44, лог `logs/atlas_solver.log`, записи `scripts/atlas_solver_bot/data/live_*.jsonl`.
- Подписанты = KEY_3 0xEdbd и KEY_4 0x1cD7, бонд Atlas 0.175 ETH каждый; на кошельках ≈0.005 → полосы V6/VT6№2/LEFT/gov Moonwell без газа.
- Маржа 2%, мин. профит $10, стоп при потере бонда 0.05 ETH, kill-файл `data/ATLAS_SOLVER_STOP`.
- TG (14.11 ~11:45): пуши солвера 📤✅🥈❌⚪👀➕➖⚠️🛑🗓 из `journal.py`; команды le-base `/solver` `/bonds` (бонды с цепи) `/solver_bids` `/solver_stop` `/solver_start` (`tg/solver_cmds.py`), блок в `/status`; состояние `data/atlas_solver_state.json`.
- Бонд обязан покрывать газ всего metacall при победе (~0.14 ETH при 15 gwei), иначе InsufficientEscrow молча.

**Why:** владелец 14.11: «хочу стать солвером и смотреть по факту»; новых денег не заливать — бонд из полос, «те пути себя не доказали».
**How to apply:** первые реальные раунды разбирать по `report.py` + TG; вернуть полосам ETH — unbond → 64 блока → redeem от подписанта. Связано: [[project-atlas-solver-step1-2026-11-14]], [[project-atlas-solver-strategy]].
