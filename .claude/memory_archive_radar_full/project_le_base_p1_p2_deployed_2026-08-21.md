---
name: project-le-base-p1-p2-deployed-2026-08-21
description: le-base — P0+P1+P2 ревью исполнений задеплоены на Virginia 13:49 UTC 21.08; открыт только газ на операторах
metadata: 
  node_type: memory
  type: project
  originSessionId: ff8aa3eb-6278-4a84-a718-36ea0e6b4c4c
  modified: 2026-08-21T16:53:21.926Z
---

**le-base (Base/Morpho): P0+P1+P2 из ревью исполнений задеплоены на Virginia 2026-08-21 13:49 UTC.**
Коммиты `6a011ceb` (P0-1/P0-2), `81ff8ec3` (P1-1/P1-2/P2), `8ec04923` (bootstrap DEX-spot).
Чек-лист и разбор — `liquidation_engine_base/docs/fixes/2026-08-21_LE_BASE_EXECUTION_PIPELINE_REVIEW.md`.

**Why:** за 9 суток боевого режима 0 исполнений при рынке $5 715 премии за 9.6 суток.
Пять причин, ни одна не про гейты (дефекта Arbitrum-21.08 здесь нет по построению) →
[[project-le-base-execution-review-2026-08-21]].

**How to apply:**
- 🔴 **Единственный открытый блокер — P0-3, газ на операторах.** По 0.0004 ETH; под type-2
  нода резервирует `gasLimit × maxFeePerGas` → подписуемый потолок ≈ $11 прибыли. Нужно
  0.02–0.05 ETH на каждый из `0x1C137093`/`0x3F41272b`/`0xEdbd00e5`/`0x1cD78507`.
  Пользователь сказал, что пополнит сам. Пока не пополнено — исполнений не будет,
  и любые новые «почему не стреляем» упираются в это, а не в логику.
  После пополнения — спросить про `MORPHO_RBF_ENABLED` → [[feedback-remind-enable-morpho-rbf]].
- **Что теперь можно спросить у БД, чего раньше было нельзя:** `liq_gate_skips`
  (у Morpho-строк есть `market_id` и `onchain_hf`, gate-имена `MORPHO_CONFIRM`/`MORPHO_FLOOR`/
  `MORPHO_ROUTE`/`MORPHO_PROFIT`/`MORPHO_EXEC`/`MORPHO_GATE0`) и `missed_liquidations`
  (чужие `Morpho.Liquidate` с конкурентом, премией по формуле Morpho и `filter_reason`).
  Пустая таблица теперь означает «событий не было», а не «мы не смотрели» — но проверять
  это независимым `eth_getLogs`-сканом всё равно стоит: 21.08 за 2.4ч на всём Base не было
  НИ ОДНОЙ ликвидации Morpho, распределение крайне хвостовое.
- **Проверено на живом проде после деплоя:** 482 записи, все несут ratio-якорь, модельный HF
  совпадает с ончейн-HF; вотчлист впервые с 12.08 растёт (650→712), `evict_held=0`,
  `errors=0`, `adm_queue≈52.5k lag≈40мин`; 12/12 Chainlink + 6/6 DEX-spot цен.
- **Новый периметр:** cbADA, cbDOGE, KTA. stkWELL и mBASIS НЕ добавлены и добавлять не надо —
  $8 ликвидности на все venue и RWA без пулов соответственно; они видны в
  `missed_liquidations` как `collateral_not_whitelisted`, это правильная запись.
