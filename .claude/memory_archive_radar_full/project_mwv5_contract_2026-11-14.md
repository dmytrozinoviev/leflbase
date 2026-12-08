---
name: project-mwv5-contract-2026-11-14
description: "14.11 MWV5 0x32223102 задеплоен (граница долга заёмщика в битах 64..127 deadline → Skipped(10) ≈60k газа) + MTKP (mark_taken из пуша denim); код 0854253d; LIVE 14.11 05:54:18 UTC, бэкап pre_MWV5_20261114_055350"
metadata:
  type: project
---

MoonwellLiquidatorV5 `0x32223102976e726986BDea230E46B8F746731174` (owner 0x567E nonce 249, операторы KEY_1..4 nonce 250–253),
код `0854253d`. V5 = V4 + `borrowBalanceStored(borrower) < floor` → Skipped(10) до accrue/флеша; floor в битах 64..127
deadline (мантисса 56 << показатель 8). Движок: `MOONWELL_CONTRACT_V5=1` + адрес V5 (V4=1 тоже), `MOONWELL_MIN_DEBT_FRAC` 0.75.
MTKP: `moonwell_worker.on_liquidate_push` → `moonwell_shot.mark_taken` (`MOONWELL_TAKEN_PUSH` 1).

**Why:** ночь 13→14.11 платные по уже взятым — Skipped(8) за 0.84–1.17M газа (−$21), см. [[project-pour-review-2026-11-14-night]].
**How to apply:** LIVE 14.11 05:54:18, бэкап `backups/pre_MWV5_20261114_055350/`. Откат — адрес V4 0xf7fD…27E4 без флага V5.
Приёмка по событию: MoonwellSkipped(10) с малым газом. См. [[project-mwv4-contract-2026-11-13]].
