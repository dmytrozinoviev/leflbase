---
name: project-le-base-race-tip-full-balance-2026-10-29
description: "le-base 29.10: _race_tip_pct урезает tip под 100% баланса полосы (без GAS_BALANCE_RESERVE_PCT и L1-fee OP Stack) → секвенсер \"insufficient funds\" на призах $233/$107 (Atlas, денег не стоило); BL 3dc131e8 LIVE 29.10 06:47 (резерв 95% + потолок проигрыша 10% баланса)"
metadata:
  node_type: memory
  type: project
  originSessionId: 010969f6-ac41-4491-8a04-aca34fbf91c2
  modified: 2026-10-29T06:23:46.165Z
---

29.10 01:49 и 02:06 UTC выстрелы svr_unlock cbADA (0x36ca2Fba $233, 0x72B1Bd30 $107) отклонены всеми узлами: `insufficient funds for gas * price + value`. Расчёт точный: tip = bal // gas_limit − base_part (8.905e15/1116700 − 0.015 = 7.9594 gwei; 8.7537e15/1099800 − 0.015 = 7.9444) → gasLimit×maxFee = весь баланс, а узел OP Stack резервирует ещё L1 data fee. Код: `workers/svr_shot.py` `_race_tip_pct` (и проверка в `_race_tip_floor`) — не применяет `GAS_BALANCE_RESERVE_PCT` (0.95), который есть в `cache/gas_cache.clamp_fee_to_balance`.
Оба приза взял Atlas внутри tx разлока — потеря $0, но в крахе с не-Atlas деньгами крупный выстрел умрёт так же.

**Why:** владелец думал, что движок уже подстраивается под баланс — подстраивается, но без запаса.
**How to apply:** ✅ BL 3dc131e8 LIVE 29.10 06:47:46 (бэкап `backups/pre_BL_20261029_064726/`): `_lane_budget` (GAS_BALANCE_RESERVE_PCT 0.95) + `_skip_loss_cap` (tip×SVR_SKIP_GAS 90k ≤ SVR_SKIP_LOSS_MAX_PCT 0.10 баланса; метка `tip=X(cap Y)`). Владелец: MAX_DAILY_RACE_LOSS_USD=50 не менять; Atlas не отсекаем (в потоке флешблоков нет квитанций — проверено 29.10). Приёмка — по событию: нет insufficient funds у SVR-выстрелов. Ликвидация по частям тут не рычаг: тело долга — флеш-заём, кошелёк платит только газ. См. [[project-morpho-paths-mp-2026-10-27]], [[reference-le-base-lightsail-burst-credits]].
