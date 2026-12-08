---
name: project-proliv-2026-08-22-atlas-svr-unlock
description: Пролив 22.08.2026 05:00-05:12 UTC на Arbitrum — все 3 ликвидации забрал Atlas/SVR через unlock внутри своей же tx; наши гейты сработали верно
metadata:
  type: project
---

Пролив 2026-08-22, 05:09–05:12 UTC (WETH −4.0% 2504→2403, LINK −10% 12.30→11.05).

**На чейне за 00:00–06:40 UTC ровно 3 ликвидации Aave v3 Arbitrum, все 3 — Atlas** (`to`=EntryPoint `0x8ad1ae9d…`, селектор `0x4317ca01`): 03:20:35, 05:11:24 (наш `0x07c4e9Ff`, WETH/USDC), 05:11:39 (`0x548998f3`, LINK/USDC). Compound: 0 absorb. Morpho: 0.

**Ключевой факт (проверено логами агрегаторов):** `SecondaryRoundIdUpdated` (topic `0x8d530b9d…`) эмитится **внутри самой ликвидационной tx Atlas** — блок 497099547 tx `0xb377131d…` (WETH) и блок 497099605 tx `0x7564e99a…` (LINK). До их tx applied-цена AaveOracle была ВЫШЕ liq_price (WETH applied 2426.22 vs liq 2410.47), т.е. позиция была нелликвидируема ни для кого, кроме держателя unlock'а. Reactive-пайплайн структурно не мог взять ни одну — подтверждение [[project-atlas-net-economics]] и ATLAS.md.

**Наши два выстрела 05:11:25 (revert not_liquidatable, ~$0.57 газа суммарно) — зомби-файры:** applied-цена флипнулась на 2406.66 именно из-за unlock'а Atlas, наш `svr_apply_scheduler` увидел смену через newHeads и разбудил снайпер уже ПОСЛЕ того, как Atlas в той же tx позицию починил. Гейт 12s (`svr_applied_unknown` в 05:11:22, ws_lead=939ms) блокировал **правильно**; ослаблять его нельзя.

**Фиксы сделаны и задеплоены 22.08** (коммит `af7ebf5c`, разбор в `liquidation_engine_v3/docs/fixes/2026-08-22_PROLIV_ATLAS_SVR_UNLOCK_ZOMBIE.md`):
- **FIX-SVR-UNLOCK-ZOMBIE** — при любом `SecondaryRoundIdUpdated` читаем receipt этой tx, достаём `LiquidationCall` и инвалидируем заёмщиков через `process_liquidation_call_fast` ДО wake снайпера. Unlock без ликвидаций ничего не блокирует.
- **FIX-NH-BASELINE** — `_check_one` не снимала `pending` → 65.9k строк `APPLIED(nh)` против 2.9k настоящих за сутки; и, что важнее, inline-`await gather` не давал вызвать `ws.recv()`, из-за чего WS-подписка на unlock отставала на 25-40s (unlock 05:11:24 залогирован в 05:11:51). Теперь `_commit_applied_flip` + `create_task` + `_inflight`.
- **FIX-REVERT-CLAIM-GAP** — `clear_execution` снимался до `_classify_revert` (0.3-0.5s), cooldown ставился после → дубль-файр. Провизорный cooldown 1.5s на входе в revert-ветку.

**Ловушка, найденная попутно:** `_extract_event_data` (`services/aave_state_listener.py`) корректен ТОЛЬКО для topics в bytes — в строковом пути адрес чистится через `lstrip("0x")`, что съедает и ведущие нули значения; заёмщик `0x07c4e9Ff…` декодировался в мусор и событие молча отбрасывалось. Нормализовать в bytes перед вызовом (как в `debt_burn_scanner._handle_liquidation_log`).

**Что проверить после следующего пролива:** появились ли строки `[SVR_SCHED] UNLOCK_LIQ`, упало ли число `APPLIED(nh)` (было 65.9k/сутки), сократился ли лаг `UNLOCK(nh-ws)` против события на чейне.
