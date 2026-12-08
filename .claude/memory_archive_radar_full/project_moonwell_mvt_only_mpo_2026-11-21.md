---
name: project-moonwell-mvt-only-mpo-2026-11-21
description: 21.11 13:18 MPO — Moonwell только MVT до средств; кэш-пути и TG-пропуски непокрытых путей выключены и флагами; как вернуть
metadata:
  node_type: memory
  type: project
  originSessionId: 05b8ffe6-c3e3-4aa3-8fad-3877aa260610
  modified: 2026-11-21T13:19:04.509Z
---

21.11.2026 13:18:34 UTC MPO (`ad75c744`) LIVE на le-base-44: `.env` `MOONWELL_CASH_PUSH=0`, `MOONWELL_CASH_REFILL=0`, `MOONWELL_TG_MISSED_PAID_ONLY=1`. Moonwell = только MVT (KEY_2) до появления средств. Бэкап `backups/pre_MPO_20261121_130001/`.

**Why:** 20.11 (TWO/MVTON) пути выключили только деньгами (`MOONWELL_OWN_LANES` пуст), а код кэш-путей продолжал считать кандидатов (CPU) и слать TG «пропуск … не кандидат». Владелец: «остались только пути из последнего коммита — к остальным вернёмся, когда будут средства». Повод — 21.11 12:27: cbBTC 0xb6c9 $214, Repay в сухой mcbBTC (#61) → бэкран 0xceb3fe7e #62 в том же блоке, 54 gwei × 1.02M ≈ 0.056 ETH. С залогом cbBTC ≈78 позиций под водой ждут кэша — это ниша MCV.

**How to apply:**
- Выключая путь, выключать и его код/флаги + TG-пуши, а не только деньги на полосе.
- НЕ выключать `MOONWELL_REST_PUSH` (гейтит метку «взят» MTKP для MVT) и `MOONWELL_PAID_UNLOCK` (гейт MVT).
- Возврат при средствах: флаги 1/1/0 + restart; MCV против 0xceb3fe7e — ставка ≥50% премии, потолок `MW_CV_TIP_CAP_GWEI` > 50.

Связано: [[project-two-paths-2026-11-20]], [[project-mcv-off-return-later-2026-11-18]].
