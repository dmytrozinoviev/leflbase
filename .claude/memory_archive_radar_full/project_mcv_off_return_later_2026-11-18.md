---
name: project-mcv-off-return-later-2026-11-18
description: "⏳🔔 MCV (Moonwell путь 9) ВЫКЛ 18.11 из-за нагрузки CPU; полосы KEY_7/8/9 опустошены → KEY_4; вернуться, когда решим вопрос с нагрузкой le-base-44"
metadata:
  type: project
---

**Что выключено (18.11 ≈20:25 UTC, решение владельца):** MCV — Moonwell путь 9 (стоящие validity tx за пополнением сухого
рынка залога), `MW_CV_ENABLED=0` в `/opt/le-base/.env` (остальные `MW_CV_*` — LANE/PINNED/STATUS_SEC — оставлены как были).
Причина: CPU бота ×2 (22→49 с/мин с MCV4 16.11 23:07: три потока `mw_cv_*` + общий plan_split) → кредиты Lightsail 0, steal 50%.
Итог за 2 сут: 156 постановок, 8906 перекатов, 0 посадок, $0; дыра переката фактически p50 9 с (а не 22 мс по замыслу).

**Деньги (18.11 ≈21:20 UTC):** весь баланс KEY_7 `0xb0a907Ab`, KEY_8 `0x5F127C0C`, KEY_9 `0x87F90C68` (по 0.0055) →
KEY_4 V6 `0x1cD78507` (самая прибыльная полоса по факту 09–16.11), `scripts/lane_transfer.py … --keep 0 --go`:
tx 0x541c5ebb, 0xed80bd9b, 0x147912eb; KEY_4 0.1497 → 0.1661. Полосы MCV пусты; setOperator на Moonwell `0xFB5149a7` у них остался.

**Why:** нагрузка важнее пути без единой посадки; рынок пути ≈$4.2k/нед премии (≈$1.1k — боты N+1, ≈$3.1k — `0xceb3fe7e` в том же блоке).
**How to apply — вернуться, когда решим с нагрузкой** (переезд на не-burstable хост или CPU стабильно < 30% с кредитами > 0):
1) переделать MCV так, чтобы маршрут считался ОДИН раз в общем скане, а не в каждом потоке полосы (`workers/mw_cash_vt.py`), и
   починить перекат (gap p50 9 с); 2) замер CPU по потокам до/после (/proc task stat + py-spy dump); 3) пополнить KEY_7/8/9
   (`lane_transfer.py` с KEY_4), `MW_CV_ENABLED=1`. Связано: [[project-mcv-cash-validity-2026-11-16]],
   [[reference-le-base-lightsail-burst-credits]], [[project-lanes-map-2026-11-16]].
