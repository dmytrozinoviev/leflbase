---
name: project-morpho-base-review-2026-10-22
description: "Ревью Morpho Base 22.10 — 72 ч на цепи 98% Atlas в tx разлока, открыто ≈$25; выстрел попадает в тот же блок, но структурно мимо; общий kill switch паузит Morpho из-за пыли Moonwell"
metadata:
  node_type: memory
  type: project
  originSessionId: cc0c1d05-d344-4db1-95e5-6a61a5121f78
  modified: 2026-10-22T21:06:09.504Z
---

Ревью 22.10 (вечер UTC), скан цепи scratchpad `scan72.py`: 72 ч — 65 Liquidate Morpho Base, $26.85k погашено; Atlas (EP 0x583dcfef) 20 шт $26.3k (98%) — все внутри своей tx разлока; прочие 45 шт $543 (премия ≈$25: yoUSD $270, mBASIS $205 — RWA без DEX, остальное пыль). missed_liquidations прода = цепь (64/65).
Наши 3 выстрела: WETH 08:10 +1 мс после разлока, ack секвенсера 24 мс, тот же блок idx241 — Atlas idx68 в tx разлока → MorphoSkipped(1); cbZEC 16:48 / cbADA 16:51 — след. блок. Итого с августа 0/99.
30 дн: не-Atlas деньги только в дни краха (08.10 $78k, 15.10 $12k — окно deadlock, 28.09 $5k), тихие дни $0–250, 18–22.10 $1–8/день.
Покрытие по долгу (Morpho API): $4.58B, в периметре $2.17B; непокрыто — RWA/частный кредит (HERMES, USR, mGLO, COPS/GUARD/PROOF/REMIT) без DEX; хвост ликвидных ≈$1–2M (superOETHb, uniBTC, yoETH).
Дефекты: (1) kill switch общий — 20:59 деплой aae38e21 дал 14 MoonwellSkipped(4) deadline passed (пыль SF подписана со старым N) → SOFT PAUSE 5 мин всего движка; Skipped (status 1) считаются ревертами; MAX_DAILY_RACE_LOSS_USD=5 под PE ≈ 6 проигранных гонок WETH ($0.84) — пауза в окне краха. (2) 21:02 прод откатан, HEAD aae38e21 ≠ прод. (3) метка mapped_not_watchlisted у целей SVR_SHOT (0xfA44 стреляли) — метрика врёт. (4) операторы ≈0.001 ETH: резерв крупного выстрела 1.4M газа × 1.24 gwei ≈ 0.0017 ETH — тянет одна полоса.

**Why:** владелец спросил «есть ли жизнь на Morpho Base и готов ли движок» после пролива 22.10.
**How to apply:** латентностью Atlas-деньги не взять; ставка — крах (остатки после Atlas), OCR2-фиды (cbETH/AERO transmit). Связано: [[project-le-base-perimeter-extra-2026-10-22]], [[project-moonwell-review-2026-10-22]], [[project-le-base-proliv-2132-2026-10-17]].

✅ 22.10 21:14 UTC п.(1) закрыт: KS-MW `add7fd54` LIVE — kill switch Moonwell отдельный (KILL_SWITCH_SPLIT_MW=1, MW_PAUSED_UNTIL, пороги MOONWELL_MAX_* = общие 5/$5/$5); откат KILL_SWITCH_SPLIT_MW=0. Прод = HEAD (869a6157 откатил aae38e21 п.1–2). Открыто: Skipped (status 1) всё ещё считаются ревертами; лимиты $5 под PE.
✅ 22.10 21:21 UTC KS-RACE `01dd37f0` LIVE: пауза по лоссу больше не перевыставляется раз в 10 с (было бы ~сутки простоя + TG каждые 10 с); гонки — с конца прошлой паузы; .env: Morpho race $15 / пауза 15 мин (решение владельца), Moonwell race $5. Откат KILL_SWITCH_LOSS_FIX=0 / .env.bak.20261022_212103_pre_KSRACE. «Skipped считаются ревертами» — была моя ошибка: гонки = competitor/not_liquidatable (сбрасывают серию), ревертом считается только MoonwellSkipped(4) deadline — верно.
