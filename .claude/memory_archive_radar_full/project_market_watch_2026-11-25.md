---
name: project-market-watch-2026-11-25
description: Сторож рынка ops/market_watch.py на Hetzner (крон 04:00 UTC) — находки новых ниш/площадок/соперников в БОТ ДВИЖКА (не исследовательский)
metadata:
  type: project
---
25.11 владелец: находки рынка доставлять в бот движка (@myarbbase0_bot), не в исследовательский. Токен — `~/research/.tg_engine` (600) на pylnist.
Сторож: `arb_engine_base/ops/market_watch.py`, пороги `config/market_watch.json`, план §8.6; состояние/кэш `data/market_watch/` на Hetzner.
**Why:** раньше никто не сравнивал день с прошлыми (XDP $533 → $31 незамечен).
**How to apply:** новые отложенные ниши — добавлять в `watched` конфига и выкладывать на Hetzner (rsync config/); шум — править пороги, не отключать. См. [[project-s19-night-research-2026-11-25]].
