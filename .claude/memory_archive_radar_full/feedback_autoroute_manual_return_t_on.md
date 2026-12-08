---
name: feedback-autoroute-manual-return-t-on
description: Ручной возврат автомаршрута в auto_routes.json — status on И t_on = now (иначе autoroute снова снимет по старому dropped) + сбросить pending_restart
metadata:
  type: feedback
---

03.12: вернул 0xb775↔7ea7 и 0xd0b5↔7ea7 (снятые по OOG k8) только сменой status → через 12 мин autoroute снова поставил
off_revert: правило «событие dropped.t > t_on». Маршруты не торговали ≈ 1 ч.

**Why:** ops/autoroute.py §5 сравнивает время события `dropped` в autoroute_events.jsonl с `t_on` маршрута.
**How to apply:** ручной возврат — `status on`, `t_on = time.time()`, убрать `t_off`; в autoroute_state.json
`pending_restart = false` (иначе autoroute сам рестартует движок после 30 мин аптайма); затем рестарт движка вне пролива.
Связано: [[project-e2-venue-venue-2026-12-03]].
