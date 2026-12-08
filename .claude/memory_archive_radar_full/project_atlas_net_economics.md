---
name: project-atlas-net-economics
description: Atlas/SVR-сегмент ликвидаций Aave — солвер отдаёт ~99% бонуса как бид протоколу, маржа ~3% (заходить невыгодно)
metadata:
  node_type: memory
  type: project
  originSessionId: 5b981730-abb8-4a2a-81b7-83261085af94
---

2026-06-16. Расследование «сколько Atlas-ликвидаторы реально кладут в карман» (виджет «Сегменты рынка» в dashboard/frontend/src/pages/Competitors.tsx). Тулкит: liquidator_market_analysis/arbitrum/aave_v3/ (FINDINGS.md, ATLAS_ARCHITECTURE.md, scripts/).

**ИТОГ (после ДВУХ коррекций — верно):** Atlas = аукцион Chainlink SVR. Через Atlas солвер **отдаёт ~99% бонуса ликвидации как бид** в governance-казну протокола (`RBACTimelock 0x52b93fca`), себе оставляет **~3%**. Вся Atlas-группа за месяц заработала ≈**$6.4k на всех** (НЕ $218k). Заходить солвером в Atlas/SVR **невыгодно** — протокол рекаптурит почти весь OEV, аукцион сжимает маржу до ~нуля. Мы НЕ упускаем $218k: «доминирование Atlas» на дашборде = рекаптур протокола, а не богатеющие конкуренты. Усиливает [[project_cross_pool_arb_no_edge]]: на SVR-фидах OEV забирает Chainlink/Aave.

**Финмодель (gross>$50, 955 событий/682 tx/31 актор, ~13 мая–15 июня 2026):**
- Atlas-аукцион: 230 tx, gross $222k, бид→протоколу $220.7k (99%), солвер net $6.4k (3%)
- самостоятельные вне Atlas EP (только vanity-бот `0x8888888881`): 95 tx, gross $8.6k, бид $0, держат ~97% — но мелочь по объёму (обычный рынок ликвидаций)
- total gross $234k; бид всегда нативным ETH (`bidToken=address(0)`).

**КАК ОШИБЛИСЬ (урок метода):** Коррекция #1 дала «нетто ~94%, упущено $218k» — детектор бенефициара по net-ratio≥0.5 нашёл `0x52b93fca` (ratio 1.0) и принял за «сейф прибыли». На деле `bidAmount` из события `SolverTxResult` РОВНО = нативный приток `0x52b93fca` в каждой tx, и платят ему 30 разных ликвидаторов ⇒ это получатель БИДА (казна), не солвер. **Адрес с net-ratio 1.0 ≠ бенефициар; в OEV-аукционе это казна, куда платят ставку. Всегда сверять с явным `bidAmount` из событий аукциона.** Фикс: `BID_SINKS={0x52b93fca, 0xce37d417}` в atlas_net_trace.py.

**Метод/скрипты (canonical: liquidator_market_analysis/arbitrum/aave_v3/scripts/; деплой /opt/radar-dashboard/collector/, кэш+данные /opt/radar-dashboard/data/):**
- `atlas_net_trace.py` — нетто vs gross; prestateTracer (Alchemy) + ERC20; бенефициар по net-ratio; исключения zero/WETH/AavePool + aave_reserves.json + BID_SINKS. Цены из ног leg_usd/leg_raw с BAND-клампом.
- `atlas_bid_scan.py` — РЕШАЮЩИЙ: декод `SolverTxResult.bidAmount` → бид/gross. Показал 99%.
- `atlas_cost_scan.py` — газ (~$0.05/tx) + получатели ETH. `build_aave_reserves.py` — денилист резервов.

**Архитектура on-chain:** EOA-бот→Atlas EntryPoint `0x8ad1ae9d`.metacall(`0x4317ca01`)→ `transmit` SVR-агрегатора `0xac116abb94` + execute solver-контракта `0xd12810b1`(прокси→impl `0xddef73a332`); бид→`RBACTimelock 0x52b93fca`; gas-payer EOA `0x12cdc19f`.

**Механизм аукциона = bid, НЕ latency-гонка (подтверждено on-chain):** sealed-bid в коротком окне; auctioneer сортирует solverOps по биду, on-chain пробует по убыванию пока один не исполнится → выигрывает наибольший УСПЕШНЫЙ бид; доступ в слоты solverOps[] гейтит репутация. Данные: 420 tx, в 411 ровно 1 solverOp (relay отобрал оффчейн), в 9 — два, всегда «больший бид первым», при реверте топ-бидера право следующему. ⇒ наша latency до sequencer edge НЕ даёт (нужна лишь успеть в окно); для серчера bid-гонка ХУЖЕ скоростной (отдаёшь ~99% vs оставлял весь бонус).

**Онбординг солвера (доки Chainlink, permissionless):** бонд ~0.1 ETH (`depositAndBond` на Atlas), контракт с `atlasSolverCall(...)` (ISolverContract/SolverBase, платит bidAmount в Execution Environment), бот к `wss://svr-bid-endpoint.chain.link/ws/solver`, EIP-712-биды, слать в ОБА аукциона. Но смысла нет при марже ~3%.

**Где искать edge дальше:** протоколы/сети БЕЗ SVR (там бонус ещё у серчеров) — тем же тулкитом. Atlas/SVR — «занятая» зона.
