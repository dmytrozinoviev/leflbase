---
name: project-coverage-gap-deepscan-starvation
description: "Реальная дыра покрытия watchlist: deep-scan cap 10k starve'ит хвост из 26k активных → near-liq не попадают в watchlist"
metadata: 
  node_type: memory
  type: project
  originSessionId: 0f4fe1a1-536b-4944-9570-36b7a650c9f9
  modified: 2026-08-02T10:15:07.821Z
---

Разбор 2026-06-19 (Aave-движок). Жалоба: на дашборде заёмщики помечены HOT, но цена не
обновляется. Два слоя:

**1. Дашборд (пофикшено, [[reference-compound-self-heal-vs-aave-stale]] не связано):** экран
borrowers показывал здоровых разгрузившихся как HOT — tier/eff_hf для off-watchlist строк
считались по `positions.health_factor` (bd_hf, замораживается на breakdown, устаревает на
дни). Фикс в `dashboard/collector/api/queries.py:borrowers_list` (коммит 9fb2977a): для
off-wl брать свежий `borrowers.last_hf`. bd_hf оставлен справочной колонкой.

**2. РЕАЛЬНАЯ дыра покрытия движка (НЕ пофикшено — структурное):**
- `borrowers_overview.coverage_gap` = active(is_active=1) с last_hf<1.30, которых НЕТ в
  live-watchlist. Было 519.
- Проверка on-chain: смесь. Старые (last_seen>7д) = закрытые позиции (debt=0, мусорный
  is_active). Свежие (last_seen<1д, ~31%) = **genuine near-liq на поддерживаемых парах**,
  не отслеживаемые live. Пример: `0x19f1A5FC62…` WETH/WETH HF=1.0028 debt=**$89,879**, не
  в watchlist.
- **Корень:** конвейер admission `deep-scan → borrowers_queue → hf_batch → breakdown →
  watchlist` не покрывает широкую базу. `db.get_deep_scan_borrowers(limit=10000)` берёт
  `ORDER BY last_seen DESC LIMIT 10000`. Eligible-набор (never_scanned 10,768 + hf<band)
  ≈ 16-18k ≫ cap 10k → cap съедается свежайшими (поток never-scanned новых заёмщиков),
  сталый хвост (где сидят near-liq с last_seen>18ч) НИКОГДА не пересканируется. На момент
  разбора 79% активных (20,979/26,481) не видели скан >7 дней. hf_batch при этом голодает
  (`get_batch` пуст между 2ч deep-scan'ами; `[HF_BATCH] sent to breakdown` = 0 за 24ч).
  Доп: post-restart первый deep-scan только через 7200с (`_last_deep=time.time()` на старте).

**Сделано 2026-06-19:** гигиена класса-1 — `scripts/cleanup_closed_borrowers.py` (on-chain
Multicall3 getUserAccountData, помечает is_active=0 только confirmed debt=0, fail-skip).
Прогон на Ohio: 26,481 проверено, **1,731 закрытых → is_active=0**, 0 ошибок. active
26,481→24,751, coverage_gap 519→**362**.

**СДЕЛАНО 2026-06-19 (коммит 7468cd61, задеплоено+рестарт):** `get_deep_scan_borrowers` —
2 бага покрытия исправлены:
- **(1) NULL last_hf исключался** (БОЛЬШОЙ): `last_hf<=0` для NULL → falsy → **9,920**
  активных с NULL last_hf НИКОГДА не дискаверились. Фикс `last_hf IS NULL OR last_hf<=0`.
  eligible 3,575→13,497.
- **(2) freshest-first cap starve'ил хвост:** `ORDER BY last_seen DESC LIMIT 10000` →
  заменено на oldest-first `COALESCE(last_seen,'0') ASC LIMIT` (re-scan свежих малоценен;
  near-liq держит watchlist-путь). Бэклог (NULL+сталые) дренится за 1-2 цикла (2-4ч).
  Проверено: func(10000)=10000, func(None)=13497. ⚠ деплой: rsync -a НЕ обновил (mtime/.pyc)
  — пришлось scp + rm __pycache__; всегда проверять `grep` на сервере после деплоя.

**✅ ДОРЕШЕНО (3-й фикс, коммит 884a3f88):** причина «0x19f1A5FC застрял 20ч» = после
рестарта первый deep-scan только через 2ч (`position_refresh_worker._last_deep=time.time()`
+ устаревший коммент «bootstrap уже сделал»; но `bootstrap_watchlist()` широкую базу НЕ
queue'ит — печатает «cold scan deferred to refresh_worker»). Фикс: первый deep-scan через
`_DEEP_SCAN_BOOT_DELAY_SEC=120с` после старта. Вживую после рестарта 10:38: deep-scan на
boot+120с (queued 6653), **0x19f1A5FC обработан hf_batch 10:38/10:41** (HF=1.003, $89k →
watchlist), last_seen обновлён. **coverage_gap 519→0, watchlist 2795→5924.** Цепочка
deep-scan→hf_batch→watchlist заработала для широкой базы.

**⚠️ СЛЕДУЮЩИЙ КОНСТРЕЙН (выявлен, транзиентный пока):** deep-scan-флуд (6653 раз в 2ч + на
boot+120с) на ~10 мин задушивает **breakdown** — hf_batch и breakdown делят общий cold RPC
слот (~2 req/s, `acquire_cold_slot`); hf_batch хогает его на наплыве → breakdown голодает →
PENDING-заглушки (liq_price=0, hf_batch add_position("PENDING")) копятся (пик 1262/5924),
`[WATCHDOG] breakdown likely failing`. Само-восстанавливается когда наплыв сольётся
(PENDING 1262→850, watchdog ушёл). НЕ-same-asset PENDING до финализации не стреляют (нет
liq_price); same-asset (WETH/WETH) liq_price=0 штатно (sweeper-путь). Если станет
постоянным/будет мешать — варианты: отдельный RPC-слот для breakdown, дросселировать
deep-scan флуд (чанки), или приоритет финализации PENDING. Метрика positions.updated_at в
SQL ненадёжна (TEXT timestamp) — мерить тренд PENDING (liq_price=0) в watchlist_live.

**✅ RPC-АНАЛИЗ (2026-06-19, docs/RPC_MAP.md) — критичный путь УЖЕ изолирован, структурный
фикс НЕ нужен:**
- `acquire_cold_slot` = глобальный self-throttle **3 req/s** (один лок, `services/rpc_cold_pool.py`),
  делят hf_batch + non-HOT breakdown + refresh + near_cascade + interest_accrual + dex_liq +
  utilization. 3 req/s — защита от 429 на **arb1 (priority-first index 0)**, не провайдерный
  лимит (в пуле ещё 12 no-quota провайдеров, недозагружены).
- **Aave breakdown двухпуловый** (`position_breakdown_worker`): **HOT (HF<1.02) → отдельный
  warm_pool** (arb1→Ankr→Infura→Nodereal, НЕ cold slot) → имминентный near-liq breakdown
  защищён от hf_batch-флуда. Только **non-HOT (1.02–1.30 OBSERVATION) → cold slot** →
  флуд тормозит финализацию ТОЛЬКО далёких позиций (не критично). PENDING-наплыв транзиентный
  (1262→375 за 15мин, сам сливается).
- **Compound той же проблемы НЕ имеет** (лучше спроектирован): (1) `rpc_protocol_pool` —
  ОТДЕЛЬНЫЙ 3 req/s бюджет, не делит Aave cold pool; (2) `get_attack_w3` — выделенный
  un-throttled keep-alive для near-liq; (3) одностадийный `compound_scan_worker._scan`
  (fetch+publish сразу, нет разрыва hf_batch→breakdown). Контеншн hf-vs-breakdown отсутствует.
- Опциональный минорный апгрейд (если транзиентная OBSERVATION-задержка станет мешать):
  перевести non-HOT Aave breakdown на выделенный не-arb1 слот (Lava/Tenderly, свой 3 req/s),
  как attack_refresh. Низкий приоритет — пока не делать, наблюдать.

**Тоже не сделано:** авто-чистка закрытых позиций (периодический debt=0→inactive; разовый
`scripts/cleanup_closed_borrowers.py` есть). Опции для cap при steady-state>cap: поднять cap.

**✅ ВЕРИФИКАЦИЯ ЭФФЕКТА (2026-07-04, dashboard.db):** фиксы 06-19 закрыли класс.
IN_DB_NOT_WATCHLISTED до 06-19: 699 ликв / $185,198. После 06-19 (~2 недели):
не-Atlas **111 ликв / $17** (max $12, из них 106 never-scanned пыль, 2 настоящих
промаха на $2); Atlas 25/$1,750 (атомарные бандлы, невыигрываемо). NOT_IN_WATCHLIST
не-Atlas после фикса: 23/$0. Итог: структурная дыра покрытия ЗАКРЫТА, остаточная
не-Atlas утечка = пыль. Item больше не в бэклоге; опциональной остаётся только
авто-гигиена debt=0→inactive.

**✅ ПЕРЕПРОВЕРКА 2026-07-26 (30 дней, движковая missed_liquidations):** хвост
`in_db_not_watchlisted` выглядел как $685/73 события — **это был артефакт детекта Atlas по
адресу**. Проверка по tx-подписи (to==EntryPoint / селектор metacall) показала: все 4
крупнейших ($434 USDC/USDC, $82×2 WETH/USDC, $71 WBTC/USDC) — Atlas; итого $670 из $685.
Реальная не-Atlas утечка хвоста = пыль, как и в замере 07-04. Пул `last_hf IS NULL`
(160 активных, ротируется, старейший 06-19) проверен on-chain выборкой 14 старейших —
**у всех debt=$0**, это закрытые позиции с мусорным is_active, не дыра покрытия
(тот самый нерешённый item debt=0→inactive). Заёмщик `0x99Ca1cec` с NULL HF и тремя
ликвидациями за 8ч — все три забрал Atlas, потери нет.

**🔴 2026-08-02: класс НЕ был закрыт — третий механизм + ФИКС (задеплоен).** Разбор
движения 08-01 18:00 UTC вскрыл, что замеры 07-04/07-26 «остаток = пыль» смотрели
**только на не-Atlas**. Разбивка Atlas-промахов за 14д: `watchlist_missed` $993.69
(5 шт — структурный SVR, гейт `GATE12s_svr` отработал верно, precompute был готов)
vs `not_discovered` **$238.25** (6 шт) — и вот это НЕ структурное, а наша дыра:
`0x1c721671` $198.89 (WETH/USDT, HF никогда не фетчился с 06-03; после ликвидации
hf_batch тут же дал HF=1.116 — обязан был быть в watchlist при пороге 1.40) и
`0x35016dF0` $33.31 (positions заморожен на debt=0/hf=9999 с 06-19). **Урок: считать
утечку по обеим категориям — Atlas как ликвидатор ≠ структурная непобедимость;
`not_discovered` означает, что до гейтов дело не дошло вообще.**

Корень (не находился раньше): **`mark_borrower_inactive()` — дверь в одну сторону.**
`get_deep_scan_borrowers` фильтрует `is_active=1`, поэтому погасивший заёмщик выпадал
из вселенной НАВСЕГДА и был невидим, когда занимал заново. Замер on-chain 08-02:
из 1370 строк, деактивированных после 06-15, **58 держат живой долг ($1.18M), 5 из них
на HF 1.00–1.05**. Второй, меньший: deep-scan верит **устаревшему** last_hf — строка,
замороженная на 1.6, не проходит WETH-бэнд (<1.4), сколько бы реальный HF ни уплыл
(20 активных строк <1.40 on-chain, $143k). Бакет `last_hf IS NULL` (165) на 08-02
проверен — **0 живых**, он действительно не течёт.

**Фикс FIX-COVERAGE-RESURRECT (2026-08-02, задеплоен на Ohio + рестарт):**
`config.RESURRECT_SCAN_*` + `db.get_resurrection_candidates/mark_resurrect_checked`
(новая колонка `last_resurrect_check` + индекс — только в `_migrate`, см.
[[reference-dashboard-schema-migration-order]]) + `_resurrect_scan()` в
`position_refresh_worker`. Раз в час пробит срез 4000 неактивных через
`AaveHFFetcher.fetch_batch` (он сам отсекает debt==0) → в hf_batch едут ТОЛЬКО живые,
и `upsert_borrower` поднимает им is_active=1. Сортировка `last_seen DESC` при NULL-
курсоре → недавно деактивированные (где сидят все 58) попадают в ПЕРВЫЙ срез.
⚠️ Ключевое проектное решение: нельзя слать весь срез прямо в hf_batch — upsert
безусловно ставит is_active=1, это реактивировало бы ~161k мёртвых строк и завело бы
churn-петлю с position_breakdown. Плюс staleness-escape в `get_deep_scan_borrowers`
(`DEEP_SCAN_MAX_STALE_DAYS=3.0`) — набор 6590→24113 на 2-3 цикла, потом сам оседает.

**Ещё два бага, найденные боевыми прогонами того же дня (все задеплоены):**
- **Дроп батча очередью.** Sweep слал воскрешённых как `PRIORITY_COLD`, а
  `borrowers_queue` дропает ВЕСЬ COLD-батч при `qsize>5000` — deep scan заливает 10000,
  и первый sweep выбросил все 1971 (в логе честное «1971 re-activated», в БД **0**).
  Фикс: `add_borrowers` возвращает число принятых, воскрешённые идут **WARM**, при дропе
  не штампуются и переспрашиваются; мёртвые штампуются всегда.
- **`RESURRECT_MIN_DEBT_USD=100.0`.** `fetch_batch` отсекает только РОВНО нулевой долг →
  заёмщик с одним wei проходил полный путь до watchlist и breakdown. Из 2615
  воскрешённых **2056 держали <$1** ($125 на всех). Это те самые строки, что C2-фикс
  вычистил, — я открыл ту же петлю слоем выше. Эффект на живых данных: sweep 4000 давал
  2958 воскрешений → стал давать **96 + 2833 dust skipped**, деньги при этом остались.

**Итог фикса (проверено прямым `getUserAccountData`, не по нашей БД): 511 реальных
воскрешений** против исходной оценки в 58. Среди них `0x0F8Dd218` — **$20.84M долга при
HF 1.0343** (LT 95%, вероятно e-mode коррелированная) и `0x05858b7A` — $56.7k при
**HF 1.0092 и LT 78%**, т.е. настоящая cross-asset цель в 0.9% от ликвидации. Все были
`is_active=0`, невидимы месяцами.

Коммиты на ветке `fix/coverage-resurrect-2026-08-02` (запушена в origin):
`5e72cc99` (sweep+escape) → `dc251761` (корень NULL-evidence + WARM + Morpho-счётчики) →
`31a1e6bd` (docs) → `ac81fa08` (dust floor). **В master НЕ смержено** — смержить или
открыть PR. Тесты 381 passed (+35 новых в `test_resurrect_scan.py` и
`test_inactive_null_evidence.py`), 4 падения pre-existing.
Полный разбор: `liquidation_engine_v3/docs/2026-08-02_COVERAGE_RESURRECT_AUDIT.md`.

**⏳ ПРОВЕРИТЬ ПРИ ВОЗВРАТЕ (договорено 2026-08-02, вернуться ~04-05.08):**
1. **Главная метрика — деньги, а не логи.** `missed_liquidations` за период после 02.08:
   `reason='not_discovered'` должен уйти в **ноль** (было $238.25/14д, из них $232 —
   две позиции). Считать ОБЕ категории, и `is_atlas=1` тоже: Atlas как ликвидатор ≠
   структурная непобедимость, `not_discovered` означает, что нас не было до гейтов.
   `watchlist_missed` ($993.69 — SVR) закрыть нельзя, он останется.
2. **Полный обход sweep'а.** 161k неактивных при 4000/час → ~40ч, т.е. к 04.08 первый
   круг должен замкнуться. Проверить `SELECT COUNT(*) FROM borrowers WHERE
   last_resurrect_check IS NULL AND is_active=0` → должно идти к нулю. Если круг прошёл
   и всё спокойно — можно поднять `RESURRECT_SCAN_BATCH` 4000→8000-10000.
3. **Куда осел `avg_age`.** На момент замера 24 мин и медленно рос; baseline ДО фикса —
   30-40 часов (см. [[reference-watchdog-stale-baseline]], там же почему `stale=60%` это
   норма и с чем НЕЛЬЗЯ сравнивать). Ждём steady state где-то между. HOT (36-38) и
   backpressure (0) — вот что реально сигналит о проблеме.
4. **Незакрытый корень: 91 764 строки `is_active=0` с записанным `debt=0`.** Сколько из
   них погасили по-настоящему, а сколько получили ноль из-за частичного/неудачного
   ответа RPC (класс [[feedback-breakdown-silent-skip-fix]] — silent skip в except).
   Sweep их переберёт сам, но корень может быть тот же. NULL-ветка уже закрыта
   (FIX-INACTIVE-NULL-EVIDENCE), эта — нет.
5. Остальные 4 точки `mark_borrower_inactive` (`ZOMBIE_EVICT`, `STALE_HF_EVICT`, dust ×2)
   намеренно НЕ трогали — они означают «не можем обработать», а не «долга нет», и гасят
   конкретные петли (BUG-84-B, C2). Страхуются sweep'ом. Пересматривать только если
   sweep покажет, что они массово хоронят живых.

**Метод-урок сессии (важнее конкретных фиксов):** трижды принял рапорт за результат —
«1971 re-activated» при нуле в БД, «воскрешение работает» при 79% пыли, «всплеск сам
осядет» при неверной точке отсчёта. Каждый раз ловила ТОЛЬКО проверка состояния и
состава, а не чтение логов и счётчиков.

Тесты: `tests/test_resurrect_scan.py` + `tests/test_inactive_null_evidence.py` (35 шт).
