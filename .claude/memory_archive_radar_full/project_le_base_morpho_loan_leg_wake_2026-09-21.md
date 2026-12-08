---
name: project-le-base-morpho-loan-leg-wake-2026-09-21
description: "le-base 21.09 — debt-side на Morpho это НЕ машинерия Aave, а ratio-оракул + индекс пробуждения по обеим ногам; горячий путь не просыпался на долговой ноге, фикс задеплоен"
metadata: 
  node_type: memory
  type: project
  originSessionId: 408bc4d0-8ab7-4c6e-9aeb-ac5b39c224fd
  modified: 2026-09-21T14:21:25.094Z
---

**2026-09-21, задеплоено на Virginia (коммит `a9899811`).**

На Morpho оракул рынка — это **отношение** (коллатераль в единицах займа), поэтому рост
loan-актива роняет HF ровно так же, как падение коллатераля. Отдельный debt-side механизм
Aave (`volatile_debts` / `debt_liq_price` / `CROSS_UP_DEBT`) рынку **не нужен и его там нет** —
это правильный дизайн, а не пробел. Не ищи его снова.

`services/morpho_positions_fetcher.py` хардкодит `debt_liq_price: 0.0` и не ставит
`volatile_debts` — так же и в v3. `volatile_debts` заполняет ТОЛЬКО `aave_positions_fetcher.py`
(Compound ставит `()`), поэтому при `SUPPORTED_PROTOCOLS = ["morpho"]` вся Aave-машинерия
debt-side на Base мертва — и это ожидаемо.

**Что было реально сломано:** отбор кандидатов в ГОРЯЧЕМ пути.
`cache/morpho_watchlist.py` ключуется только коллатералем, и `_morpho_preconf_fire` +
скан-цикл брали кандидатов как `_mwl.get_positions(asset)`. На рынке cbBTC/WETH тик по WETH
не поднимал ни одного кандидата — позицию дотягивал WARM-воркер (`morpho_hf_worker` →
`_notify_update(coll)`), то есть уже после запечатанного блока. Preconf-фора ~2с терялась
целиком. Тот же класс промаха, что cbADA 28.08.

**Математика была цела:** гейт `morpho_gate.py:559` пересчитывает HF сам через
`compute_live_hf_morpho` + `_engine_price_fn` — оба ratio-based и preconf-aware. Поэтому
фикс отбора не может дать ложный файр: `hf` влияет только на очередь и лог.

Фикс: `_morpho_loan_leg_candidates()` / `_morpho_candidates_for_asset()` в `sniper_loop.py`
через `morpho_asset_index` (фидер уже вёл его по ОБЕИМ ногам, `morpho_scan_worker.py:248`).
`MORPHO_LOAN_LEG_WAKE_HF=1.02` — общий порог с `MORPHO_ARMED_ONCHAIN_HF_MAX`, не 1.005:
модельный HF смещён относительно оракула рынка в обе стороны. Критерий приёмки в логе —
`[SNIPER_FAST] phase1_armed morpho … loan_leg=N`.

**Размер рынка (замер 21.09, blue-api):** волатильный loan-актив на Base Morpho = $21.3M из
$3.53B; за вычетом коррелированных LST/PT-пар остаётся **$1.22M** в 18 рынках, крупнейший
cbBTC/WETH $263k. То есть чинили ради отладки контура, а не ради денег — [[feedback-core-principle]].

См. также [[project-le-base-proliv-2026-08-28-cbada]], [[project-virginia-le-base-instance-2026-08-12]].
