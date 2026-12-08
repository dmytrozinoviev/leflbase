---
name: project-lanes4-solver-off-2026-11-20
description: "20.11 09:07–09:09 UTC: солвер Atlas ВЫКЛ, бонд 0.35 → полосы (LANES4), VT2G без паузы (KEY_5 0.31), MCV снова LIVE с одним потоком-сканером (MC1); балансы и SWEEP"
metadata:
  type: project
---

**Решение владельца 20.11** (после ревью ночи 19→20.11 и пробы CPU): солвер без капитала ≈0 → выключен (`ATLAS_SOLVER_LIVE=0`, `systemctl disable atlas-solver`), бонд 0.175×2 выведен (`deploy_live.py unbond --go`), деньги — в гонки вне Atlas.
**Балансы 09:09 UTC:** KEY_5 VT2G 0.310 · KEY_4 V6 0.151 · KEY_3 LEFT 0.150 · KEY_2 MVT 0.100 · KEY_6 VT6 0.049 · KEY_8 MCV cbBTC 0.030 · KEY_9 MCV USDC 0.015 · KEY_7 MCV плав. 0.015 · KEY_1 0.010 · owner 0.0044 = 0.834 ETH.
**SWEEP_TARGETS** K6:0.05 → K4:0.15 → K2:0.10 → K1:0.01 → K3:0.15 → K5:0.30 → K5:0.5 → K4:0.3 → K3:0.3 → K5:1.0; излишек → KEY_5.
**MC1** (`workers/mw_cash_vt.py`): скан MCV — один поток `mw_cv_scan` раз в 3 с / по событию кэша; полосы читают итог. Проба 20.11 (старый MCV): MCV +11.3 с/мин, машина без солвера 23.2% (порог Lightsail 30%). Цифра 18.11 «+27 с/мин» устарела.
Логика раскладки: вне Atlas за крах-неделю $150k — гонки чаевых (cbETH/AERO $88k → VT2G; Moonwell платный разлок $3.95k → MVT; сухой кэш $2.46k → MCV); упор — баланс полос.

**Why:** солвер не окупается без инвентаря ([[project-pour-review-2026-11-20-night]]); деньги вне Atlas проигрываются по балансу полос.
**How to apply:** приёмка по событию (первый пролив): `[VT2] landed … src=vt2g` (gasUsed/limit 0.7–0.85), `[MCV] landed`, MVT ставки ≥10 gwei; CPU/кредиты — сторож TG. Откат: бэкап `backups/pre_UNB_MC1_20261120_090435/`, `.env.bak.20261120_090435_pre_UNB_MC1`. Заменяет [[project-lanes-map-2026-11-16]]; закрывает [[project-mcv-off-return-later-2026-11-18]].

**20.11 10:00 UTC MV2L/MVG:** вторая полоса MVT — KEY_1 `0x1C137093` (все рынки, кроме cbXRP), KEY_2 — cbXRP; страж principal у условных tx MVT (чтение mainnet.base.org). KEY_1 убран из `MOONWELL_OWN_LANES` → свои выстрелы Moonwell выкл (решение владельца, «новый кошелёк не нужен»). KEY_5→KEY_1 0.05: **KEY_5 0.260, KEY_1 0.060**, SWEEP KEY_1:0.05. Разбор: платный разлок $3.95k/крах, 13 из 24 событий без нашей tx (одна цепочка на один агрегатор). Бэкап `backups/pre_MV2L_20261120_095910/`.

**20.11 10:22 UTC SWF (`4f7aeb19`):** SWEEP после взятия V6 — сразу по сдвигу nonce цепочки (было из итога раунда, ≈40 с до денег на полосах), `SWEEP_KICK_DELAY_SEC=1`. Приёмка — `--- kick … (V6 nonce …)` в `~/probes/sweep/cron.log`.

**20.11 12:31 UTC K10+VDC (`5219c251`, решение владельца «ничего не пропускать»):** свои выстрелы Moonwell снова ВКЛ — новый кошелёк KEY_10 `0x149BD31f` (`MOONWELL_OWN_LANES`, в OP_POOL_EXCLUDE, оператор Moonwell 0xFB5149a7), 0.02 ETH с KEY_5 (0.2397), SWEEP KEY_1:0.05 → KEY_10:0.02. Morpho: условная пачка V6 от $5 (было $25), ставка пыли ≤ 50% приза/газ (`V6_VT_DUST_TIP_PCT`). Повод: 12:07 Moonwell $11 и 12:08 cbLTC $17 → `no_operator`. Перевод с полосы с условной tx: стоп le-base + ждать ≥15 с, иначе «replacement underpriced».

**20.11 12:48 MTP7:** MOONWELL_TIP_PROFIT_PCT 0.30 → 0.70 (владелец: брать мелкие цели, не в убыток; защита PAYBACK_MULT 1.2 + стоп $5/сут). Откат — 0.30.
