---
name: project-moonwell-paid-unlock-2026-10-19
description: "MW-PAID LIVE 19.10 07:58 — Moonwell платный разлок сами (V3 0x2Dc6…4C43, MOONWELL_PAID_UNLOCK=1, порог $5); MW-PAID-D (Dual в блоке разлока Atlas) LIVE 08:52 как страховка краха"
metadata:
  node_type: memory
  type: project
  originSessionId: 47029fb9-939f-4b09-9907-1a6380ee02e4
  modified: 2026-10-19T08:00:57.440Z
---

19.10.2026 07:58:45 UTC на le-base выкачен MW-PAID (код 715d75f4, доки 52e722bc): MoonwellLiquidatorV3 `0x2Dc6bfEe0089Bc39FB831E3E9184F2aFe3614C43` (V1 `0xCA37…CC11` остаётся для отката). На transmit OCR2-обёртки кандидат с залогом на ней стреляет сразу через `liquidatePaid`, если оценка ≥ $5; иначе ждём N*.

**Why:** 18.10 21:09 AERO $1.39 — конкурент `0x59D7E90b` оплатил `updatePriceEarlyAndLiquidate` в блоке transmit (N*−5 #92), мы ждали N*. Владелец: «на крупных повторится — делать сейчас»; порог $5, капитал позже. Платный путь даёт ликвидатору 30% излишка (≈2% погашения); в платных гонках ставки малые (p50 0.018 gwei) — решает приход после transmit.

**How to apply:** приёмка по событию — первый `[MW_SHOT] live signed paid … wrapper=` → квитанция (MoonwellPaidUnlock / Skipped(8)) и verify. В LiquidateBorrow на платном пути liquidator = обёртка (0x3623c921 = AERO), не бот. Dual-обёртки: посылка «~половина платных» ложная — 58 событий R5 были до перехода на Dual (28.08); после — 10 событий, $3 бонуса, один бот 0x6ca955f5 в блоке R после метакола (161f94cc, MW_PAID §6). Dual-платный = только страховка краха → **MW-PAID-D LIVE 19.10 08:52** (b31c7c5a, `MOONWELL_PAID_DUAL=1`): платный подписан на transmit Dual, удержан до cutoff T+6, разлок Atlas во флешблоке (`on_dual_unlock`) шлёт его в блок R; V3 тот же, форк D1 = победитель 52 341 713. Откат: `MOONWELL_PAID_DUAL=0`. Откат: `MOONWELL_PAID_UNLOCK=0`. Связано: [[project-moonwell-review-2026-10-15]], [[project-moonwell-mw0-plan-2026-10-12]].

**23.10 15:18 MW-PAID-MIN:** `MOONWELL_PAID_MIN_USD=0.10` в `.env` прода (было $5 по умолчанию) — решение владельца ради статистики взятий после проигрыша пыли AERO 13:34 (0x3623 платно в N*−5). Порог общий OCR2+Dual; базовый газ ≈$0.02–0.03 не в оценке (EXCL_GAS) — $0.10 покрывает. Бэкап `.env.bak.20261023_151836_pre_MW_PAID_MIN`. После первых квитанций — вместе с порогами PE пересмотреть.

**25.10 12:52 MW-PAID-MIN 0.05:** `MOONWELL_PAID_MIN_USD=0.05` (было 0.10) — решение владельца после проигрыша AERO 05:50 (оценка $0.07 < $0.10, конкурент 0x3623 платно в N*−5). Бэкап `.env.bak.20261025_125209_pre_MW_PAID_MIN005`.
