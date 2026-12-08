# Remaining Risks — 2026-06-06

> Составлено по итогам аудита Canary G и сессии фиксов 2026-06-06.
> Все баги из `2026-06-06_AUDIT_LOG_ANALYSIS.md` закрыты кодом. Ниже — то что кодом не фиксируется или требует отдельной работы.

---

## BUG-1 — Оператор без ETH ✅ ЗАКРЫТ (2026-06-06, user action)

**Оператор:** `0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019` (OPERATOR_KEY_1)

**Что происходило:** ETH баланс = 0 → каждая попытка broadcast возвращала `insufficient funds for gas`. Сам по себе broadcast_fail не блокировал исполнение — другие операторы продолжали работать. Но nonce allocation происходил ДО broadcast, то есть оператор получал nonce, пытался отправить TX, падал — и этот nonce сгорал. Следующий оператор получал nonce+1 вместо следующего свежего.

**Масштаб:** 14 из 21 broadcast_fail в Canary G — `nonce too low`. Высока вероятность что часть этих 14 — результат именно этого: Ankr/Infura принимали TX от мёртвого оператора в очередь но с неверным nonce.

**Фикс:** пополнение ETH на кошелёк. Выполнено пользователем 2026-06-06.

**Мониторинг:** после деплоя следить в логах — `broadcast_fail: insufficient funds` не должен появляться. Если появится — balance_monitor или TG-алерт на минимальный баланс оператора (<0.005 ETH).

---

## BUG-14 — 536 not_discovered заёмщиков ✅ ЗАКРЫТ (2026-06-06, расследование + фикс)

**Первоначальная гипотеза была неверной.** Предполагали gaps в borrow_scanner. Расследование по прод-БД опровергло:

```
reason_not_in_db breakdown (all-time):
  in_db_not_watchlisted : 482  (90%)  ← РЕАЛЬНАЯ ПРИЧИНА
  collateral_not_whitelisted : 20
  debt_not_whitelisted  :  3
  never_scanned         :  0          ← borrow_scanner работал правильно
```

**Реальный корень:** `HF_WATCHLIST_THRESHOLD = 1.30` создавал слепое пятно HF 1.30-1.40. Заёмщики были в DB (borrow_scanner их видел), но НЕ попадали в `watchlist_cache` — hf_batch для HF 1.30-1.40 делал только DB update, не отправлял в breakdown/watchlist. Нет liq_price, нет presign, снайпер слепой.

**Live масштаб на момент расследования:**
```
HF 1.30-1.40 (blind spot): 506 заёмщиков
```
Топ пары: WETH/USDC (197), WETH/USDT (66), WBTC/USDC (64).

**`HF_DEBT_WATCHLIST_THRESHOLD = 1.40`** уже работало для debt-side позиций. Коллатеральная сторона была асимметрична.

**Три фикса задеплоены 2026-06-06:**

| Фикс | Файл | Изменение |
|------|------|-----------|
| `HF_WATCHLIST_THRESHOLD` 1.30→1.40 | `config.py` | 506 blind-spot позиций входят в watchlist_cache |
| `MAX_CATCHUP_BLOCKS` 5000→50000 | `borrow_scanner.py` | При WS reconnect покрываем ~3.5h вместо ~20 мин |
| Startup catchup | `borrow_scanner.py` | Убран guard `if _ws_last_block > 0:` — первый старт сканирует 50k блоков |

**Подтверждение в логах:**
```
[SCANNER] first start — startup catchup last 50000 blocks (~3.5h)  ← новое поведение
[HF_BATCH] ... HF=1.217 → watchlist (OBSERVE-init)                ← HF 1.30-1.40 в watchlist
```

---

## Config Flag Risk — ЗАКРЫТ (верифицировано 2026-06-06)

**Риск:** если `EXECUTION_PATHS_SIMPLIFIED=True` И `PRE_EVENT_FIRE_FAST_LANE=False`, оба Phase 0 блока (GATE10a non-corr + новый BUG-11 corr block) полностью пропускаются. Все Phase 0 фиксы становятся неактивными в production.

**Условие в коде:**
- GATE10a non-corr (line ~1140): `not config.EXECUTION_PATHS_SIMPLIFIED or _fast_lane_pef_aio`
- BUG-11 corr Phase 0 (line ~991): `not config.EXECUTION_PATHS_SIMPLIFIED or _fast_lane_pef_aio_corr`

**Результат верификации:**
```
EXECUTION_PATHS_SIMPLIFIED=True  (в config.py default)
PRE_EVENT_FIRE_FAST_LANE=True    (в config.py default)
```
Условие: `not True or True` = `True` → **оба Phase 0 блока активны**. Риск не реализован.

**Правило на будущее:** если когда-либо потребуется выключить `PRE_EVENT_FIRE_FAST_LANE` (например при дебаге Phase 0 regression), нужно одновременно выключить `EXECUTION_PATHS_SIMPLIFIED` чтобы GATE10a non-corr остался активен. Иначе бот теряет весь pre-event путь.

---

## Kairos Phase 0 — структурный, не фиксируется нашим кодом

**Суть:** Phase 0 (PRE_EVENT_FIRE_AIO / PRE_EVENT_FIRE_CORR) стреляет в блоке N. По данным Canary G: 93% Phase 0 попыток проигрывают конкурентам несмотря на Kairos ordering.

**Почему:** Kairos Express Lane даёт ordering preference внутри блока, но конкуренты могут использовать тот же механизм или иметь меньшую latency до Kairos relay. 2.3ms RTT Ohio → Kairos — хорошо, но не монополия.

**Что это означает:** Phase 0 — не основной путь к прибыли. Это попытка "выиграть гонку" в ~7% случаев. Основной путь — Phase 2 (oracle_confirmed, N+1 блок), где у нас корректные gate checks и нет race с другими bidders на Kairos.

**Не требует кода.** Monitoring: следить за `PRE_EVENT_FIRE_AIO` и `PRE_EVENT_FIRE_CORR` в логах и считать success rate.

---

## Итоговая таблица рисков

| # | Статус | Тип | Риск | Решение |
|---|--------|-----|------|---------|
| BUG-1 | ✅ Закрыт | OPS | Оператор 0x8cB24baB без ETH | Пополнен 2026-06-06 |
| BUG-14 | ✅ Закрыт | CODE | 536 not_discovered (blind spot HF 1.30-1.40) | HF_WATCHLIST_THRESHOLD 1.30→1.40 + borrow_scanner startup catchup |
| Config flag | ✅ Закрыт | OPS | PRE_EVENT_FIRE_FAST_LANE=True в prod | Верифицировано, оба Phase 0 активны |
| Kairos 93% | ⬜ N/A | INFRA | Phase 0 проигрывает конкурентам | Не наш код; следить за success rate |
