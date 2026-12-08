---
name: project-mcv-cash-validity-2026-11-16
description: "⛔ ВЫКЛ 18.11 ≈20:25 UTC (CPU ×2 → кредиты Lightsail 0; 0 посадок/$0 за 2 сут). Было: 16.11 22:18 UTC MCV LIVE — Moonwell путь 9: стоящие validity tx за пополнением сухого рынка залога (кэш ≥ redeem, страж principal), полоса KEY_7 0xb0a907Ab ($10 с KEY_3); повод VIRTUAL 21:51 (бот 0x20f63594 в N+1, мы N+3)"
metadata:
  node_type: memory
  type: project
  originSessionId: e4b1f652-88d5-40e5-b672-afe76adeb8ec
  modified: 2026-11-16T22:25:27.288Z
---

**Что:** `workers/mw_cash_vt.py` (коммит `f465e0f3` + фикс скана), флаг `MW_CV_ENABLED=1`, полоса `MW_CV_LANE`=KEY_7
`0xb0a907Ab3d98675a4A1eAdF72774EC58C7024745` (кошелёк владельца, `.env` `MORPHO_OPERATOR_KEY_7`, в `OP_POOL_EXCLUDE`, НЕ в SWEEP_TARGETS).
setOperator на Moonwell `0xFB5149a7` (tx 0x2b8adb7c), 0.0055 ETH с KEY_3 (tx 0x8cec21cf). Цепочка до 6 условных `liquidate`:
`balanceOf(mColl)` в слоте базового токена (маска 255 бит) ≥ redeem плана · `accountBorrows[borrower].principal` (слот 16 mToken) `=` текущему · block ≤ ub.
Слоты балансов 20 рынков в `BAL_SLOTS` (подмена состояния, сверка 20/20; wrsETH нет). Ставка 10% оценки/газ, пол 0.5 gwei.

**Why:** 16.11 21:51 Mint в сухой mVIRTUAL → `0x20f63594` (7 EOA) взял 8 позиций ($1.6k долга, ≈$110) в N+1, наш cash push — N+3.
После Denim флешблоков нет; быстрее логов — только стоящая условная tx в блоке триггера ([[reference-base-validity-transactions]]).
13–16.11 ≈14 пополнений с выстрелами (cbBTC/cbETH/USDC/VIRTUAL). На 16.11 22:2x ждёт кэша mcbETH `0x3772a13e` cbETH/USDC — валовая премия ≈$1.4k.

**How to apply:** приёмка по событию `[MCV] landed … ok=1` в блоке Mint; строка `[MCV] status` (MW_CV_STATUS_SEC=120 на приёмку — вернуть 600)
показывает scan short/no_plan/low/ok. 🔴 Ловушка: `liquidation_quote` при кэше 0 отдаёт repay=0 → `rank_pairs` выкидывает сухую пару — размер для MCV
считать по `uncapped_markets` (начислить ДО подмены кэша, иначе exchange_rate). Отдельный процесс не планирует маршруты (пулы — в живом движке).
Локальный `Radar/tmpmw.txt` с ключом — попросил владельца удалить. Связано: [[project-lanes-map-2026-11-16]], [[feedback-guards-everywhere-no-paid-misses]].

**MCV3 22:48 UTC — перекат без дыры:** подпись на тех же nonce за 2.5 с до истечения, отправка в блок ub+1 → дыра p50 22 мс (было 2–4 с). `MW_CV_ROLL=0` — откат.
**Рынок (журнал 09–16.11):** 99 пополнений, ≈$4.2k премии. ≈$1.1k — боты в N+1…N+k (0x20f63594, 0x5ac9bc14, 0xda5953da) — бьём при любой ставке.
≈$3.1k — в том же блоке сразу за Mint: `0xceb3fe7e` ($2.3k) уже играет validity tx, tip 20–53 gwei ($44–114 газа/посадка); 0xd479fc5f, 0xcd1f5389 — 5–6 gwei.
`0x5301c7dd` — свой Mint+ликвидация+Redeem одной tx (капитал, не наш класс). Перебить 0xceb3fe7e — ≈0.1 ETH на полосе (газ-лимит × 40 gwei);
владелец 16.11: пополнение отложено, кошельков на рынок пока нет — «сначала убрать дыру на KEY_7». Сейчас целей ≥$3 только cbETH.

**MCV4 23:07 UTC (решение владельца):** KEY_8 `0x5F127C0C` → cbBTC, KEY_9 `0x87F90C68` → USDC (`MW_CV_PINNED`), KEY_7 — плавающая (остальные рынки);
по $10 с KEY_3, setOperator на 0xFB5149a7. Поток на полосу, скан общий (кэш 1 с). Профит посадки → кредит «адрес → $» в
`/opt/le-base/data/sweep_credits.json`; `owner_profit_sweep.py` гасит кредиты первыми (ETH на ту же полосу) — «профит с них обратно на них».
Решение о крупных деньгах (≈0.1 ETH на полосу, перебивать 0xceb3fe7e) — только после первых посадок `[MCV] landed … ok=1` с реальной прибылью.

**⛔ 18.11 ≈20:25 UTC ВЫКЛ (владелец):** `MW_CV_ENABLED=0` + restart. Итог 2 сут: placed 156, rolled 8906, landed 0, profit $0; дыра переката фактически p50 9 с (не 22 мс). CPU бота 22.5 → 49 с/мин (py-spy: 3 потока `mw_cv_*` ≈15% + `mw_vt`/`moonwell` в `plan_split` morpho_v5_router) → кредиты le-base-44 0 к 19:05, steal 50%. Включать снова — только с общим расчётом маршрута (не в каждом потоке полосы) и замером CPU. Полосы KEY_7/8/9 по ≈$10 остались на кошельках. [[reference-le-base-lightsail-burst-credits]]
