---
name: reference_dashboard_borrowers_model
description: "Как дашборд моделирует заёмщиков — снапшот watchlist_live.db, агрегаты overview, что значит свежесть liq_price"
metadata: 
  node_type: memory
  type: reference
  originSessionId: 4fb4dbc8-9f2a-4a7a-b75d-e4d6f14ec8a8
---

Экран дашборда «Заёмщики Live» (`dashboard/frontend/src/pages/Borrowers.tsx`,
бэк `collector/api/queries.py`). Редизайн 2026-06-14: воронка покрытия + свежесть.

**Источники данных (дашборд живёт ON Ohio, читает RO, без rsync-лага):**
- БД движка `/opt/radar/db/liquidation_engine_v3.db` — таблицы `borrowers`
  (address, is_active, last_hf, total_debt_usd, last_coll_symbol, last_seen…)
  и `positions` (per borrower+coll+debt; `updated_at` ISO двигается ТОЛЬКО при
  полном breakdown). is_active=0 = repaid/зомби. last_coll_symbol NULL = заёмщик
  ни разу не прошёл breakdown.
- Снапшот `/opt/radar/db/watchlist_live.db` пишется движком каждые **2s**
  (`services/watchlist_snapshot_publisher.py`), одна строка на заёмщика
  (дедуп до худшего HF). Это АВТОРИТЕТНЫЙ источник «что реально в watchlist»:
  tier(эвристика), presigned/_fresh, executing, liq_price, **liq_price_updated_at**,
  onchain_hf(_at), hf, pre_profit.

**Ключевые не-очевидные факты:**
- Свежесть, которую проверяет **Gate 9 STALE_BLOCK (>120s)**, — это in-memory
  `liq_price_updated_at` из снапшота (колонка «liq age»), а НЕ `positions.updated_at`
  из БД (колонка «bd age», двигается лишь при breakdown). Раньше дашборд путал их.
- Тиры HOT(<1.02)/MAINTAINED(1.02–1.10) держат liq_price свежим; OBSERVATION
  (1.10–1.40, рефреш 1800s) и DB-only (deep scan 7200s) **протухают штатно**.
  Поэтому headline-метрика — `stale_hot` (STALE только в HOT/MAINT = реальный
  риск пропуска), а не общий `stale` (он дома большой и не алармит).

**Эндпоинт `GET /api/borrowers/overview`** — все агрегаты server-side по ВСЕЙ
популяции (раньше KPI считались по 200 строкам страницы и врали): funnel
(db_total/db_active/watchlist/coverage_gap/hot/liquidatable/armed/zombies/stale/
stale_hot), liq_age-бакеты, stale_by_tier, stale_by_asset, hf_hist, coverage_sample.
`coverage_gap` = active в БД с last_hf<1.30, которых НЕТ в watchlist → потенциальные
пропуски. См. открытый вопрос [[project_coverage_gap_borrowers]].

**On-chain проб разрыва (`collector/indexer/coverage_probe.py`, v2 2026-06-14):**
сырой coverage_gap врёт (last_hf — фоссилия; бит usageAsCollateral=True бывает на
пыли ≈$0). Воркер коллектора раз в `COVERAGE_PROBE_SEC=300s` РЕПЛИЦИРУЕТ вердикт
fetch_user_positions движка: Stage1 getUserAccountData (zombie/hf/debt), Stage2 для
кандидатов — per-asset getUserReserveData (data-provider, sel 28dd2d01) + getAssetPrice
(oracle 0xb56c…, sel **0xb3596f07 single address**) + dust-guard (best_coll.usd <
MIN_DEBT_USD) + списки активов прямым импортом конфига движка из /opt/radar. Класс
(klass) в таблице `coverage_gap`: **true_miss** (поддерж. cross-asset пара, не в
watchlist — настоящий пропуск) / same_asset / out_of_scope (стейбл/пыль/frozen
коллатераль) / unsupported_debt / zombie_nodebt / untriaged (конфиг недоступен) / err.
Эндпоинт `GET /api/borrowers/coverage` → панель «Разрыв покрытия (on-chain проб)» +
KPI «TRUE MISS (probe)». 2026-06-14: true_miss=0 (движок корректен).
ВАЖНО про рантайм `/opt/radar-dashboard/venv`: eth_abi 5.2.0 есть, web3 НЕТ,
eth_utils есть НО без keccak-бэкенда → `to_checksum_address` падает; передаём
lowercase-адрес прямо в `eth_abi.encode(["address"],…)` (checksum не нужен).
getAssetPrice для frozen GMX/cbETH/rsETH пропускаем (ревертит → иначе pool.call
гоняет ротацию/cooldown на детерминированном реверте).

Деплой дашборда: [[reference_dashboard_web]]. Движок не трогаем:
[[project_dashboard_no_engine_changes]].
