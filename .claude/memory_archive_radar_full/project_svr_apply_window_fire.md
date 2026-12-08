---
name: project-svr-apply-window-fire
description: FIX-SVR-APPLY-WINDOW 2026-07-27 — выстрел в предсказанное окно применения SVR-цены (замена мёртвого PRE_EVENT_FIRE)
metadata: 
  node_type: memory
  type: project
  originSessionId: 9811631c-54b4-4b8a-8c51-76fc61cd7d52
  modified: 2026-07-26T21:32:06.261Z
---

**Что сделано (коммит 20a3c37c, задеплоено на Ohio 2026-07-26 21:18 UTC):** хирургическое послабление Gate 12s — разрешён выстрел в окне `[apply_ts, apply_ts + 2s]`, где `apply_ts = event_block_ts + cutoffTime(30s)` (момент применения SVR-раунда детерминирован). Цена будущего раунда берётся из `AnswerUpdated.topics[1]` (декод сверен on-chain: LINK round 37532 = $8.6198) → HF после применения считается точно.

Условия выстрела (все обязательны): окно открыто; `round_price / liq_price < 0.999`; есть присайн; нет per-borrower backoff и per-asset kill switch. Вне окна Gate 12s остаётся fail-closed. Путь тегируется `path_w` / `trigger_reason=svr_apply_window`, помечается `pre_event=True` → реверты ловят существующие предохранители (kill switch >20% revert rate → 10 мин; backoff 3 ранних реверта → 120s). Область: прямые Dual-фиды (WETH/WBTC/LINK/ARB/AAVE); LST-композиты (weETH/wstETH/rETH) НЕ покрыты — их будущая цена = rate × WETH, depth guard не посчитать.

**Debt-side зеркало (коммит 9af4aa0a, задеплоено 2026-07-26 21:31 UTC):** та же механика на стороне долга (кейс ARB/LINK 0x027DD3b7), порог инвертирован — раунд должен быть ВЫШЕ `debt_liq_price × gate_margin` с запасом (`round >= need / 0.999`). 🔴 FIX-C (требование on-chain HF<1) НЕ обходится — остаётся ground truth против self-hedge позиций; к моменту `now > apply_ts` цена на цепочке уже применена, свежая проверка даёт HF<1 за ~10 мс. Известная неточность: `mark_pre_event_pending(coll_symbol)` → debt-side реверты этого пути атрибутируются коллатералю в per-asset kill switch (предохранитель работает, атрибуция врёт).

Файлы: `cache/price_cache.py` (store окна), `workers/svr_apply_scheduler.py` (публикует/закрывает), `workers/sniper_gates.py` (`_apply_window_common` + `_apply_window_fire_ok` / `_apply_window_fire_ok_debt`), `config.py` (`SVR_APPLY_WINDOW_*`), тесты `tests/test_svr_apply_window.py` (16).

**Why:** замер 30 дней (2026-07-26) — все 9 реальных проигрышей конкурентам ($773) имели окно ровно 1 блок (~250 мс); мы стояли в Gate 12s, потому что своё чтение getAssetPrice не успевало (59% окон проходят через `uncertain`: stats 6415/10797).

🔴 **Это НЕ возврат `PRE_EVENT_FIRE_FAST_LANE`** (выключен 2026-06-10, остаётся False): тот стрелял ДО применения цены = гарантированный not_liquidatable на SVR-фидах. Разбор его A/B: 29 попыток path_a, 2 успеха ($197), 12 ревертов, 13 не попали в цепочку; заявленное в конфиге «0/15» базой не подтверждается, а тест шёл 05–06.06 — до FIX-SVR-APPLY (12.06), т.е. мерил отсутствовавший тогда гейт.

**How to apply:** боевой проверки ещё НЕ было — при следующем быстром движении смотреть `[SNIPER] SVR_APPLY_WINDOW_FIRE` в логе и `path_w` в `execution_attempts`. Метрика успеха: доля не-`not_liquidatable` среди path_w. Если пойдут ранние реверты (`inclusion<0`) — первым делом поднимать `SVR_APPLY_WINDOW_LEAD_SEC` не надо, он и так 0; смотреть `TRAIL` (2s) и depth guard. Связано: [[project-contested-market-audit-2026-07-19]], [[project-arb-revert-dual-liq-price-2026-07-26]], [[project-atlas-net-economics]].
