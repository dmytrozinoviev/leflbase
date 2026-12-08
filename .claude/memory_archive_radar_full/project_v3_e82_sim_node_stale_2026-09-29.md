---
name: project-v3-e82-sim-node-stale-2026-09-29
description: "v3 E8.2 29.09 — pre-event/apply-window/E10 под sim (BYPASS=false), но узел sim arb1 (CDN) отстаёт на 2–4 блока в 97% → E2 enforce заблокирован сессией E2d"
metadata:
  node_type: memory
  type: project
  originSessionId: e245c9f5-c01f-4725-9bc9-6d09dfcb9bda
  modified: 2026-09-28T21:12:48.991Z
---

E8.2 закрыта 29.09 (коммит e6ce2f34, ревью `liquidation_engine_v4/docs/2026-09-28_V3_ARBITRUM_FULL_REVIEW.md` §E8.2 / E2d).

- pre-event = `path_a`, мёртв с 10.06 (константы `EXECUTION_PATHS_SIMPLIFIED=True`, `PRE_EVENT_FIRE_FAST_LANE=False`, не из .env). apply-window и выстрел E10 = `path_w`; все три ставят `_pre_event_fire` → один флаг `ARB_SIM_PRE_EVENT_BYPASS`.
- Реплей E2 по путям: path_a — 2 успеха `ok`, 0 «sim режет деньги»; path_w за жизнь 0 файров.
- 🔴 Замер с Ohio (`scripts/e82_sim_head_lag_probe.py`, 10 мин): гонку sim выигрывает arb1 (`RPC_NATIVE`, CDN) в 96%, и его `latest` на 2–4 блока старше WS-головы в 97%. publicnode свежий, но p50 34 мс и 15–35% сбоев в бюджете 60 мс.
- Опровергнуто: «разлок sim на latest подтверждает» (вход E10). В enforce E2 резал бы E10 и первую секунду любого события. Реплей на архивном N−1 этого не видит.
- Решение: BYPASS=false; E2 `enforce` ждёт **E2d** (узлы sim + «ответ с block < блока триггера ≠ вердикт»). arb1 используется ещё в ~10 местах чтения (flip-check `svr_apply_scheduler.py:534` и др.) — инвентаризация в E2d.
- E6 — на паузе (владелец, 29.09).

**Why:** быстрый ответ узла ≠ свежий ответ — «победа arb1 586/590» в замере латентности E2 была кэшем CDN.
**How to apply:** любой вердикт по `latest` сверять с номером блока ответа против блока события; см. [[feedback-probe-the-path-not-the-chain-id]], [[project-v3-arbitrum-full-review-2026-09-28]].

**E2d ✅ 29.09 (код 5d10b084, док ed81a6b0):** флаг `ARB_SIM_FRESH_GUARD` — узлы sim publicnode/pokt-nodies/tenderly (×3), ответ с блоком ниже головы (newHeads scheduler'а SVR + ответы sim) ≠ вердикт → ждём другой узел / `rpc_fail stale`. Приёмка с Ohio: устаревший вердикт 96.7% → 0%, p50 27 мс, rpc_fail 1.2–5.5%. Устаревшие узлы: arb1, blastapi, drpc (−1 блок), **Alchemy free тоже −1 блок в 74%** — для sim не годится (лимиты 30M CU хватили бы). publicnode даёт 429 на 13–38% с IP Ohio. E3b влита 0384fb2a. E8b — через неделю после деплоя.


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [v3 E8.2+E2d 29.09: pre-event/E10 под sim; arb1/blastapi/drpc/Alchemy отстают на блок+ → E2d 5d10b084 ARB_SIM_FRESH_GUARD (publicnode/pokt/tenderly, устаревший вердикт 97%→0%); E3b влита; E6 ⏸; E8b через неделю](project_v3_e82_sim_node_stale_2026-09-29.md)
