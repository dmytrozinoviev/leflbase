---
name: project-disabled-until-capital-2026-11-09
description: "⏸ 09.11 выключено до накопления капитала на главной V6 (KEY_3 вне VT6, путь 2 cbETH, автоперевод только V6/KEY_2) — условия и значения для возврата"
metadata:
  node_type: memory
  type: project
  originSessionId: c9c00571-0ab1-4261-a8aa-79470d976b86
  modified: 2026-11-09T07:30:27.134Z
---

09.11 07:27–07:29 UTC владелец решил: извне не пополняем, копим на одной сильной полосе (ставка ∝ баланс полосы: 0.16 ETH ≈ 55 gwei
на пачку 2.5M газа, 0.5 ETH ≈ 180 gwei). Работают только условные tx: V6 VT6 на KEY_4 0x1cD7 (страж VTG2) и MVT Moonwell на KEY_2.

Выключено (прод `.env`, бэкапы `backups/env_pre_noKEY3_*`, `env_pre_SWT_*`):
- `V6_VT_EXTRA_LANES=` (было `0xEdbd00e5…` KEY_3) → вернуть, когда V6 ≥ 0.5 ETH и KEY_3 ≥ 0.1 ETH.
- `SVR_TRANSMIT_SHOT=0` (было 1; путь 2 cbETH/AERO с KEY_1: 0.002 gwei против 8–402, GIL 0.85 с) → при KEY_1 ≥ 0.05 ETH.
- `SWEEP_TARGETS=V6:0.5,KEY_2:0.015` (было `KEY_3:0.025,KEY_2:0.025,KEY_1:0.02,V6:0.25`) → при V6 ≥ 0.5 добавить KEY_3 0.1, KEY_1 0.005.
Подробно — `.claude/MORPHO_PATHS.md` § «Ревью 09.11».

**Why:** ночь 08–09.11: всё вне V6/MVT дало 0 побед и застревания (KEY_1 nonce 314), а распыление баланса снижает максимальную ставку.
**How to apply:** при каждом разговоре о балансах/полосах проверять V6 (KEY_4) — на 0.5 ETH напомнить владельцу про возврат пунктов выше.
См. [[project-review-night-2026-11-09]], [[project-msv-p3-unfinished]].

09.11 09:13: KEY_3 опустошена в V6 (0.003741 ETH, tx 0x34f6eed9) — возвращать её как вторую полосу = пополнять с нуля.

🔺 13.11 05:12: KEY_3 0xEdbd ВОЗВРАЩЁН — но как полоса LEFT (V6_VT_LEFT_LANE, 0.20 ETH с V6), НЕ как V6_VT_EXTRA_LANES; V6 = 0.20.
Порог «V6 ≥ 0.5» для пути 2 cbETH снят по сути: cbETH — аукцион газа (победитель $7.9k отдал 2.18 ETH), с нашим капиталом не включать.
См. [[project-left-atlas-cap-2026-11-13]].
