---
name: project-midnight-thread-deaths-2026-07-04
description: "Инцидент 2026-07-04 — breakdown×4/near_cascade/hf_batch умерли от SQLite lock в полночь, 17ч без breakdown'ов, промах $53; фиксы supervision+busy_timeout 30s+debt_liq rescale"
metadata: 
  node_type: memory
  type: project
  originSessionId: 5be361a9-f232-4a48-8ba5-4323b207f2f8
---

# Инцидент 2026-07-04: полуночная смерть воркеров + промах debt-side ликвидации

**Симптом:** телеграм-спам «Debt-side HF Crossing» по 0x2C48A579 (38 фантомов/день) при росте рынка; юзер думал «блокируем исполнения». Реально: 1 настоящий промах + 37 фантомов.

**Цепочка:**
1. ~00:00 UTC 2026-07-04 длинная write-транзакция (deep-scan окно) держала SQLite-лок >5s → `database is locked` убил треды `breakdown`×4, `near_cascade`, `hf_batch` (у их `while True` не было top-level try/except; супервизор их не покрывал — whitelist из 7 второстепенных).
2. 17+ часов ноль полных breakdown'ов (`positions` upserts = 0 за день). `debt_liq_price` заморожен у всех.
3. 15:09:27 реальный CROSS_UP_DEBT (WBTC coll/WETH debt, debt_liq=$1776.76 был корректен) — конкурент 0xd12810b1 забрал ликвидацию в 15:09:50 **в одном блоке с oracle-апдейтом** (профит ~$53). Блокировал наш выстрел FIX-C гейт `debt_deep_unverified` (см. ниже «Fix 1 open»).
4. После частичной ликвидации HF=1.19, но debt_liq остался $1776.76 → фантомы весь день. Sniper `_emergency_liq_refresh` → `_try_direct_hf_update` держал liq_price свежим, но debt_liq_price НЕ обновлял.

**Фиксы (задеплоены 2026-07-04 ~18:00 UTC, все проверены live):**
- `main.py`: `_SUPERVISED` расширен — breakdown×4, near_cascade, refresh, attack_refresh, hf, decision, sniper_loop, oracle_tx (FIX-SUPERVISE-ALL).
- `position_breakdown_worker.py`: crash-resilient обёртка `position_breakdown_worker()` → `_position_breakdown_worker_impl()` (лог traceback + рестарт через 5s); лог проглатываемого `_fetch_err` на HOT-фолбэке; **FIX-DEBT-LIQ-FALLBACK**: `_try_direct_hf_update` пересчитывает `debt_liq_price = P_debt × HF` (точно для одноногого долга, консервативно для мульти) и обновляет ОТДЕЛЬНЫЕ Position-объекты debt-индекса (`watchlist_by_debt_asset` хранит копии, не ссылки на коллатеральный бакет!) + сеет туда onchain_hf.
- `hf_worker.py` FIX-DEBT-PHANTOM: skip debt-crossing если свежий (<30s) onchain_hf ≥ 1.02 при debt_hf < 1.0.
- `db/database.py` FIX-DB-LOCK-30S: busy_timeout 5s→30s (hot path в БД не пишет — ждать безопасно). На рестарте 17:49 lock-смерти воспроизвелись и были пойманы wrapper'ом; после 30s — ноль.
- Тест `test_db_busy_timeout.py` обновлён под 30000.

**Fix 1 РЕШЁН как won't-do (2026-07-04, по данным дашборда за 30д):** FIX-C НЕ ослабляем.
- Промах 15:09 забрал **Atlas** (is_atlas=1, entry_point 0x8ad1ae9d, selector transmitSecondary 0x4317ca01, svr_bid=$40): серчер САМ досрочно разблокировал SVR-фид и атомарно ликвидировал в той же tx — пре-сигнала не существует, реактивно невыиграемо. Причём наш блок был GATE9_stale (мёртвые воркеры), не FIX-C.
- 30д данные (dashboard.db market_liquidations): volatile-debt liqs вне Atlas = 48 шт / **$13 суммарно**; в Atlas = 20 шт / $6,156. FIX-C (debt_deep_*) не заблокировал НИ ОДНОЙ реальной ликвидации. Ослабление = только revert-риск в Atlas-бандлы.
- Реальные деньги в не-Atlas пропусках: NOT_IN_WATCHLIST $23.3k (но $21.4k = одна ликвидация 06-06 с невайтлистнутым коллатералем, каскад-хвост), IN_DB_NOT_WATCHLISTED $7.2k, LOST_RACE $2.9k vs 0x9f83664976adc0abe9c375151b0e5b36ee7703d7.

**Разбор receipt_timeout ЗАКРЫТ (2026-07-04): исторический, фиксов не требует.**
- Механика: tx принята RPC-релеем (first_accept 6-67ms), но секвенсер молча дропнул — ни одна из проверенных tx не существует on-chain. Причина: секвенсер резервирует gas_limit×gas_price на КАЖДУЮ pending tx кумулятивно против баланса кошелька; операторские ключи ~0.001 ETH ≈ 2 tx в полёте; бёрст 5-15 конкурентных выстрелов → излишек дропнут. Прямое доказательство: attempts 677/707 (06-17) поймали синхронный `-32000 insufficient funds have 0.000523 want ~0.000525` (Compound-ключи 0x02b10d9F/0x16a8bF8c).
- Хронология: 263 таймаута 06-05 (каскад) → 34 (06-06) → 32 (06-17, Compound coldstart false-fire, закрыт SafetyGateFloor) → 1 (06-23) → 0. Все 34 LOST_RACE vs 0x9f8366 = 05-06.06, после фиксов 06-10 (FIX-1.7 hourly balance alert) — ноль. 0x9f8366 выигрывал на дельтах 50-220 блоков — медленные гонки, проигранные из-за дропов, не latency.
- Юзер: газа хватает, Kairos-биды идут с контракта — кошельки не пополнять. Опционально (не сделано): OPERATOR_LOW_ETH 0.0005→0.002 (бёрст-осведомлённый порог алерта).

**Coverage-хвост IN_DB_NOT_WATCHLISTED тоже ЗАКРЫТ** — см. [[project-coverage-gap-deepscan-starvation]]: фиксы 06-19 подтверждены данными ($185k до → $17/2нед не-Atlas пыль после).

**Аудит crash-path перед проливом (2026-07-04 вечер, рынок наверху):** скрытых прод-багов в пайплайне «падение цены → fire» не найдено. Kill switch каскадо-устойчив (not_liquidatable вне стрика, ×2 при каскаде), warm-start сеет протухшие ts (Gate 9 блокирует до рефреша). Сделано и задеплоено (рестарт 19:05 UTC, все треды живы, 0 ошибок):
- Тест-коммит: 3 corr-теста падали с 06-25 (кодировали контракт ДО FIX-REVERSE-GUARD-BYPASS: «свежий onchain_hf<1 → fire без verify»; теперь нужен ещё живой on-chain ratio-guard) + загрязнение кэша между тестами. Обновлены+1 новый. Suite baseline = 2 failed (TestHappyPath) / 240 passed.
- Коммит 3558fa41 FIX-NEVER-INF: 5 fire-path сайтов `safe_age(..., never=0.0)` (Gate 9, corr-порог, Gate 12, batch-паритет, compound_gate) считали НЕпроставленный liq_price_updated_at свежим → тихий обход stale-защит. Теперь never=inf (дефолт). Телеметрия/watchdog оставлены с 0.0 (inf загрязнил бы статистику).
- fragility → _SUPERVISED (его смерть = kill switch без каскадного ×2 → пауза посреди пролива).

**Также замечено:** 3 corr-теста сломаны коммитом f99f909d (2026-07-02), не этой сессией: test_corr_deep_verify×1 + test_corr_reverse_false_positive×2. journald хранит ~2ч (SNIPER_FAST-спам) — полуночный traceback был утрачен; диагностика тредов: `sudo py-spy dump --pid <PID>` (py-spy стоит на Ohio).
