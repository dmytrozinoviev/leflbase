---
name: project-missed-liq-investigation-jun15
description: "Факт-разбор пропущенных ликвидаций (2026-06-15): 95% — каскад 06-05, уже пофикшен; текущая утечка пыль"
metadata: 
  node_type: memory
  type: project
  originSessionId: e6996504-c6a6-4e4e-a740-2b798c5b0781
---

Полное исследование `missed_liquidations` на сервере (БД `/opt/radar/db/liquidation_engine_v3.db`, 1127 строк за 06-03…06-15), 2026-06-15.

**Главное:**
- Три бакета: `watchlist_missed` (462, $53.5k — были в watchlist, не выстрелили), `not_discovered/in_db_not_watchlisted` (502, ~$32k), `not_discovered/collateral_not_whitelisted` (35, ~$840 — стейбл-залог структурно невидим).
- **95% всех пропусков и денег — каскад 06-04…06-06 («пролив 06-05»).** Фиксы 06-10 (sweeper/crash_promotion/broadcast-drain) сработали: после 06-11 `watchlist_missed`→0, `not_discovered`→2-8/день почти всё пыль. Текущая утечка ≈$49/день, ~95% пыль ($2 dust + зомби debt=0).
- `MIN_DEBT_USD=0.1`/`MIN_PROFIT_USD=0.0` — минимум уже выключен; «снять минимальную сумму» НЕ относится ни к одному бакету.
- `liq_gate_skips` (22774): 87% — GATE11_corr по 20 китовым LST-позициям (ratio≈1.0024), НЕ пересекаются с пропущенными. Watchlist-пропуски в gate_skips не попадают вообще (0/306) — это не блок гейтами, а отсутствие реакции/проигрыш broadcast.
- Единственный не-пыльный пост-фикс промах: WETH/USDT $6117→$144 (06-11), частичная ликвидация конкурентом по SVR/applied-цене, которую наш HF-взгляд (>1.0) не видел → класс Gate 12s / SVR applied-price lag, см. [[project-v3-deploy-2026-06-03]].

**Открытые вопросы:** crash_promotion + sweeper загружаются, но фактических срабатываний в логах НЕТ (рынок спокоен) — не проверены под нагрузкой. Движок рестартовал 4× за 06-13/06-14.

Документ: `liquidation_engine_v3/docs/fixesfromdashboard/2026-06-15_COLLATERAL_NOT_WHITELISTED_stablecoin_collateral.md` (§5c — анализ revert'ов). Отдельный FULL_INVESTIGATION-док удалён оператором 2026-06-15; выводы по 3 бакетам сохранены здесь.
