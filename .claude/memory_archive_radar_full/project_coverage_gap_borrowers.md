---
name: project_coverage_gap_borrowers
description: "РАЗРЕШЕНО — coverage_gap≈203 разобран on-chain; настоящих пропусков 0, движок корректен; дашборд-проб реплицирует вердикт фетчера"
metadata: 
  node_type: memory
  type: project
  originSessionId: 4fb4dbc8-9f2a-4a7a-b75d-e4d6f14ec8a8
---

## ИТОГ (2026-06-14): движок КОРРЕКТЕН, настоящих пропусков 0.
On-chain вердикт фетчера по всем 203: **zombie_nodebt 137** (долг=0, мусор is_active)
+ **out_of_scope 62** (коллатераль = стейбл/пыль/frozen, не в COLLATERAL_WHITELIST)
+ **same_asset 4** (coll==debt, fire только sweeper) + **unsupported_debt 1** +
**true_miss 0**. Прежняя оценка «23/66 пропуска» была ОШИБОЧНОЙ: классифицировал по
биту usageAsCollateral=True, но фактический баланс WETH/WBTC ≈$0 (пыль), реальный
коллатераль — стейблы (USDC/USDT), которых движок не держит как collateral → фетчер
корректно делает dust-guard (best_collateral.usd < MIN_DEBT_USD=0.1) → return [] →
лог «[POSITIONS] … untracked pair — not blacklisting» (правильный, но шумный:
повторяется каждый цикл 04:01/06:01/08:01, те же адреса видны ещё с 06-05).
Возможный (НЕ баг) вопрос на будущее: движок намеренно не отслеживает
стейбл-коллатераль и same-asset — это ок (низкий/нулевой профит).

**Дашборд-проб v2** (`collector/indexer/coverage_probe.py`) теперь реплицирует
вердикт: per-asset getUserReserveData + getAssetPrice (oracle 0xb56c…, sel
0xb3596f07 single address) + dust-guard + списки активов прямым импортом конфига
движка из /opt/radar (os+dotenv only — import-safe; eth_utils checksum НЕдоступен в
venv дашборда → передаём lowercase в eth_abi.encode; getAssetPrice для frozen
GMX/cbETH/rsETH пропускаем — ревертит). klass: true_miss/same_asset/out_of_scope/
unsupported_debt/zombie_nodebt. KPI «TRUE MISS (probe)» = true_miss (сейчас 0).

---
### Исходная история (для контекста, оценки ниже устарели):
**ЧАСТИЧНО РАЗРЕШЕНО (2026-06-14).** Дашборд-экран «Заёмщики» показал
`coverage_gap = 203` (active в БД, last_hf<1.30, нет в watchlist_live).
On-chain проверка getUserAccountData по всем 203 разнесла их ОКОНЧАТЕЛЬНО:

- **137 = zombie_nodebt**: on-chain долг = 0 (repaid), но `is_active=1`. Мусор
  БД, не риск. Eviction (mark_borrower_inactive при debt=0) их не ловит — их
  просто не перечитывают (deep scan / breakdown до них не доходит).
- **66 = real_untracked**: реальный долг + on-chain HF в [1.0,1.3], но НЕ в
  watchlist. ← ЭТО настоящий пропуск. Худший: 0x19f1A5… $88k HF 1.0027.
- **0 = real_liquidatable (<1.0)**: прямо сейчас ликвидируемых-и-пропущенных
  нет (везение спокойного рынка), но 66 — мина.

Ключ: у 66 `last_hf ≈ on-chain HF` — движок ПРАВИЛЬНО посчитал HF<1.1 и записал,
но позиция всё равно не попала в watchlist. У многих `last_coll_symbol=NULL` →
breakdown ни разу не прошёл → «untracked-pair» цикл (evict из watchlist, is_active
остаётся 1). Все с одинаковым last_seen 08:01 — один скан тронул, HF<1.3 увидел,
не промоутнул.

**ОСТАЁТСЯ ОТКРЫТЫМ (engine-side):** почему breakdown не заводит эти 66 в
watchlist (NULL coll → fetch_user_positions пусто? неподдерживаемый
collateral/debt токен? тихий skip как BUG-STALE в except?). Это патч движка, не
дашборда — копать в position_breakdown_worker.

**Дашборд теперь это ВИДИТ непрерывно:** добавлен `coverage_probe` (воркер
коллектора, Multicall3 getUserAccountData раз в COVERAGE_PROBE_SEC=300s) → таблица
`coverage_gap` в dashboard.db → `GET /api/borrowers/coverage` → панель «Разрыв
покрытия (on-chain проб)» на экране Заёмщики: классы real_untracked/
real_liquidatable/zombie_nodebt + список реальных пропусков по HF asc. KPI
«реально не отслеж. (probe)» вместо сырого 203. Деталь — [[reference_dashboard_borrowers_model]].

**Why:** цель бота — держать ВСЕХ и не пропускать окна. 66 real_untracked —
прямой риск при следующем движении цены.

**How to apply:** мониторить панель/KPI; если real_liquidatable>0 — острый
пропуск прямо сейчас. Для root-cause 66 — дёрнуть fetch_user_positions движка по
0x19f1A5… и смотреть, почему breakdown не заводит в watchlist. Связано с
crash-promotion пропусками (514 ликвидаций 06-05 «в БД, не в watchlist»).
