---
name: project-pp-autoenable-off-2026-12-04
description: 04.12 разведчик PP вкл ТОЛЬКО отчётом (report_only), автовключение рынков pp_apply НЕ включать до итога P1; P1 волна 1 — 7 пар, 4a7a↔72ab и 72ab↔b4cb не берём
metadata:
  type: project
---

04.12 владелец: разведчик PP (Hetzner, `ops/pp_scout.py`, крон :05/:35, бесключевые RPC pool19) — только отчёт: `config/pp_scout.json` report_only → `data/pp/candidates_report.json`, сводка `ops/pp_scout_report.py` 08:10 TR в бот движка. Автовключение (`pp_apply` + таймер `arb-pp-apply` + `pp.auto_routes`) — **НЕ включаем**.

**Why:** при auto_routes false pp_apply тратит газ казны и сам рестартует движок впустую; при true — лестница ≤ $10 на мега-рынках, проба только $30, один ревёрт = стоп всего PP (E1/E2/E3); 03.12 уже выключали.

**How to apply:** вернуться только после P1 (сделки пул↔пул в пролив, 0 ревёртов) и по слову владельца. P1 волна 1: 4a7a↔6c56, 6c56↔d0b5, 6c56↔72ab, 72ab↔d0b5, 4a7a↔d0b5, b4cb↔d0b5, 6c56↔b4cb; ⛔ 4a7a↔72ab, 72ab↔b4cb (голый ревёрт на $30k). Ключи верхних уровней PP не делить с k11/k12 слоя A. Детали — `docs/sessions/PLAN_MK_2026-12-04.md` P0/P1. Связано: [[project-mk-market-scan-2026-12-04]].
