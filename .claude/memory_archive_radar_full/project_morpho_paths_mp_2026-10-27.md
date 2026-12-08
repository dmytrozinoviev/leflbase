---
name: project-morpho-paths-mp-2026-10-27
description: "Morpho Base пути 1–5 (.claude/MORPHO_PATHS.md); MP1+MP2 LIVE 27.10 10:23 (trigger_reason в БД, verify только рынки фида); таймер cutoff не нужен; MP4: v5 реплей 55/55, OOG крупного приза закрыт (газ тиков); лимит гонок 50; порог — одна полоса 0.03 ETH"
metadata:
  node_type: memory
  type: project
  originSessionId: b7bb137a-8d0e-4ca4-bcb1-18069d8fc9fd
  modified: 2026-10-27T11:29:14.366Z
---

27.10.2026: сводка путей Morpho le-base — `.claude/MORPHO_PATHS.md` (образец — MOONWELL_PATHS). Пути: 1 разлок Atlas (SVR_SHOT_ON_UNLOCK), 2 transmit OCR2 cbETH/AERO (SVR_TRANSMIT_SHOT), 3 таймер cutoff (SVR_SHOT_LIVE=0, только тень), 4 реактивный гейт ORACLE, 5 SWEEPER. Логи 27.09–27.10: 114 выстрелов, взятий 0.

MP1+MP2 (код f9842f48) LIVE 27.10 10:23:13 UTC, бэкап `backups/pre_MP_20261027_102248/`:
- MP1: `execution_attempts.trigger_reason` раньше не писался (125 записей Morpho пусты) → теперь пишется; `trig=` в `[SNIPER] FIRE`.
- MP2: `svr_shot.scan_candidates` клал рынок в `markets` до проверки фида → verify/«Наш раунд» засчитывали чужие рынки (08.10 «раунд cbBTC» = 25 ликвидаций cbETH/USDC).

Вывод по таймеру: 36 Dual-раундов по cutoff с ликвидациями (27.09–27.10), по цепи в рынках фида — 1 не-Atlas ($0), 14 Atlas. Таймер не возвращать.
Путь 2: механика принята на пыли 27.10 06:47 (блок transmit idx 73 против победителя idx 62, tip 0.0056 vs 0.5); ждём событие с призом.

**Why:** владелец попросил разбор путей Morpho по образцу Moonwell и сразу закрыть пункты.
**How to apply:** статистику путей Morpho брать из `execution_attempts.trigger_reason` (после 27.10 10:23), а не из журнала; строкам `[SVR_SHOT] verify` до 27.10 10:23 по ликвидациям не верить (чужие рынки). Связано: [[project-morpho-base-review-2026-10-22]], [[project-le-base-proliv-2410-rg-stall]], [[feedback-enabled-feature-must-produce-rows]].

**MP4 (27.10 11:26 LIVE, dad27f7d):** реплей пролива 24.10 через план движка + боевой v5 (`scripts/pe_callsim.py --any <блоки>`, eth_call Tenderly) — 55/55 ok, прибыль = оценка. Найдено: приз $2,281 (cbETH 4 ноги, 31 тик) — tx ≈1.705M газа при лимите 1.69M → out-of-gas. Фикс: `morpho_v5_router._ticks_crossed`, `V5_GAS_PER_TICK_CROSS=13_000` (план 1.703M, лимит 2.21M; Moonwell берёт тот же газ ног). `.env` MAX_DAILY_RACE_LOSS_USD 15→50. Бэкап `backups/pre_MP4_20261027_112548/`.
MP3 пересчитан с нашим газом: сейчас ≈$463; **одна полоса до 0.03 ETH (+≈0.0243) → ≈$3.07k**; 0.02 — только $780 (наш маршрут дороже победителя: 1.70M против 1.06M). Стенд `pe_callsim` при MORPHO_V5_TICK_MODEL=on обязан грузить тики (иначе «fresh paths=0» на всём).
