---
name: project-key1-off-mvt-margin-2026-11-09
description: "09.11 12:03 KEY_1 выключена (OP_POOL_EXCLUDE → пул Morpho пуст), MVT запас 10→2 bps по бэктесту; MOONWELL_PAID_UNLOCK гейтит MVT — не выключать"
metadata:
  type: project
---

09.11 12:03 UTC: `OP_POOL_EXCLUDE` += KEY_1 `0x1C137093` → пул Morpho пуст (все пути выстрела → no_operator, тест
`tests/test_key1_off_empty_pool_2026_11_09.py`); `MOONWELL_PAID_DUAL=0`; `MW_VT_PRICE_MARGIN_BPS=2` (было 10).
Повод: 11:08 cbXRP 2398 — MVT-порог не сработал (цена на −6.7 bps за границей HF=1, запас 10), mw_paid с пустой KEY_1 tip 0.05 gwei проиграл 11.9 gwei.
Бэктест 86 раундов: граница по книге точна; 10 bps упустил 2/3 (cbXRP 2351 $341, 2398 ≈$100), ложных 0; ближайший над границей +22.5 bps.

**Why:** решение владельца — играем только условными tx (V6/KEY_4, MVT/KEY_2) до накопления капитала.
**How to apply:** `MOONWELL_PAID_UNLOCK=1` обязателен — `mw_vt.enabled()` его проверяет (11:34 выключение уронило MVT на 24 с).
Возврат KEY_1 — вместе с пунктами [[project-disabled-until-capital-2026-11-09]]. Приёмка MVM — первая посадка MVT с ценой в полосе 2–10 bps; ложная посадка (`[MVT] landed … ok=0`) → поднять запас.
