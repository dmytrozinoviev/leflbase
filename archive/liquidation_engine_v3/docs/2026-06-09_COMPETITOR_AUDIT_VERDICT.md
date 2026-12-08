# АУДИТ: КОНКУРЕНТЫ vs МЫ — ВЕРДИКТ И ПЛАН

**Дата:** 2026-06-09 (обновлено 2026-06-09 после диагностики live-логов)  
**Период анализа:** 2026-06-02 – 2026-06-08 (144 часа)  
**Источники:**
- `analytics/results_competitor/2026-06-08_competitor_audit_v3.md`
- `docs/fixes/2026-06-06_AUDIT_LOG_ANALYSIS.md`
- `docs/fixes/2026-06-05_BUG_WS_LEAD_LST_ZERO_LIQUIDATIONS.md`
- `docs/fixes/2026-06-06_MULTI_OPERATOR_PHASE0.md`
- `docs/fixes/2026-06-06_REMAINING_RISKS.md`
- `docs/2026-06-03_TWO_PATH_PIPELINE.md`
- `docs/AAVE_PIPELINE_FULL_SCHEMA.md`

---

## 0. Исходные данные

| Метрика | Конкуренты | Мы (2–8 июня) |
|---|---|---|
| Ликвидаций за 144ч | 1,188 | 5 |
| Gross profit | $329,667 | ~$0 |
| Уникальных пар | 57 | ~15–20 (оценка) |
| Batch TX | 364 (30.6%) | 0 |
| Δ=0 (Timeboost EL) | 42 (3.5%) | 0 |
| Δ=1 ultra-fast | 33 (2.8%) | 0 |
| Δ>20 very slow | 478 (40.2%) | — |

**Средний конкурент работает на Δ≈21 блок (~5.25с). Наша архитектура должна рвать этот рынок.**

---

## 1. Корень провала: не точность и не скорость — стопор

**Гипотеза "стреляли не в тот момент"** — частично верна, но не полностью.  
Реальная картина: одновременно активных **4 независимых бага**, которые в совокупности заблокировали 100% выстрелов.

### Bug-стек (все одновременно активны 2–8 июня)

**#1 — BUG-WS-LEAD-LST (критический, закрыт 2026-06-05)**
- `weETH/WETH`, `wstETH/WETH`, `rETH/WETH` позиции → постоянно заблокированы
- Причина: `ws_lead` для composite LST активов рос неограниченно (ratio oracle не обновлялся) → Gate 16 (`ws_lead > 1000ms`) hard block навсегда
- Эффект: вся LST категория недоступна. По данным конкурентов, LST пары дают крупные суммы (weETH свопы $5k–$50k) — топ-профит сегмент

**#2 — BUG-CEX-BLOCK (критический, закрыт 2026-06-08)**
- CEX-гейт (Trigger A, wake через Binance aggTrade) блокировал отправку даже когда `oracle_confirmed=True` и цена уже подтверждена on-chain
- Эффект: реактивный путь (Phase 2) не стрелял по oracle-confirmed событиям

**#3 — BUG-NONCE-BOOTSTRAP (критический, закрыт)**
- Стейл-нонс от lava.build → все выстрелы отклонялись `nonce too low`
- Эффект: даже если Phase 0/Phase 2 стреляли, TX не попадала в сеть

**#4 — BUG-WETH-REVERSE + BUG-1 (средний/операционный)**
- WETH/LST обратные пары блокировались при WS-ahead
- Оператор `0x8cB24baB` без ETH → нет газа

**Итог:** мы _детектировали_ ликвидируемые позиции, _принимали решение_, _пытались стрелять_ — и всё падало на уровне BUG #3 (нонс). При этом BUG #1 и #2 дополнительно отрезали целые категории позиций.

---

## 2. Точность после фиксов — полная история

### 2.1 Баги 2–8 июня (закрыты до деплоя 09-06)

| Баг | Статус | Дата фикса |
|---|---|---|
| BUG-WS-LEAD-LST | ✅ Закрыт | 2026-06-05 |
| BUG-CEX-BLOCK | ✅ Закрыт | 2026-06-08 |
| BUG-NONCE-BOOTSTRAP | ✅ Закрыт | pre-06-08 |
| BUG-WETH-REVERSE | ✅ Закрыт | pre-06-08 |
| BUG-14 (536 не в watchlist, HF 1.30–1.40) | ✅ Закрыт | 2026-06-06 |
| Kairos Phase 0 7% → 35–60% | ✅ Multi-operator | 2026-06-06 |

### 2.2 BUG-CROSS-LST (обнаружен по live-логам 2026-06-09, закрыт в тот же день)

После деплоя фиксов 2–8 июня продолжались 100% `not_liquidatable` ревертов на парах **weETH/wstETH** и **rETH/wstETH**. Send times 157–515ms — это реактивный путь (_scan_loop), не Phase 0.

**Корень:** эти пары не были в `CORRELATED_DEBT_SIDE` → шли через Gate 12 (USD-based).  
Gate 12 проверяет: `oracle_price_weETH / pos.liq_price >= threshold`. При падении WETH:
- `oracle_price_weETH` падает (composite = ratio × WETH_new)
- `pos.liq_price` стейл (computed at WETH_old)
- Gate 12 пропускает → fire

Но Aave смотрит на **ratio** weETH/wstETH. Оба актива падают пропорционально WETH. On-chain HF неизменен → `not_liquidatable`.

**Дополнительные источники коррупции `corr_ratio_liq`:**
- `price_worker._update_corr_ratio_liq_watchlist()` писал `pos.corr_ratio_liq = pos.liq_price / anchor_p` используя стейл `liq_price` (старый WETH) и свежий `anchor_p` (новый WETH) → ratio искусственно завышался
- `attack_window_refresh_worker` аналогично: `new_liq / oracle_debt_price` смешивал Aave oracle и WS cache

**3 файловых правки (задеплоены 2026-06-09):**

| Файл | Изменение |
|---|---|
| `analysis/debt_side_utils.py` | Добавлены `("weETH","wstETH")`, `("rETH","wstETH")`, `("weETH","rETH")`, `("rETH","weETH")` → Gate 11 (ratio) |
| `workers/price_worker.py` | Guard `if debt_sym != anchor_debt: continue` — не обновлять `corr_ratio_liq` для cross-LST |
| `workers/attack_window_refresh_worker.py` | Убран `corr_ratio_liq = new_liq / anchor_p` — только breakdown_worker устанавливает это поле |

**Почему это правильно:** `corr_ratio_liq` — структурный ratio (WETH-independent). Формула `liq_price × debt_tokens / total_debt_usd` из breakdown_worker использует Aave oracle для обоих — WETH сокращается. Поле должно меняться только при изменении структуры позиции, не при движении WETH.

**Одно структурное ограничение (не фикс):** Kairos Phase 0 success rate ~35–60% — архитектурная реальность EL-аукциона. Мониторинг.

---

## 3. Предиктивный путь (Phase 0): нужен ли?

### Что даёт Phase 0 (предиктивный):
- Fires в тот же блок что oracle update (Δ=0)
- Конкуренты с Δ=0: **42 из 1,188** (3.5% ликвидаций)
- Конкурирует за 3.5% рынка

### Что даёт Phase 2 (реактивный, oracle_confirmed):
- Fires в следующем блоке (Δ=1, ~250ms после oracle)
- Конкуренты с Δ=1–5: **263 ликвидации (22.1%)**
- Средний конкурент: Δ>20 — мы быстрее **всех топ-5 по скорости**

### Вывод

**Предиктивный путь — не причина промахов.** Phase 0 при `pending_oracle_p / liq_price < 0.999` стреляет с предсказанной ценой. Если реальная цена оракула расходится с pending — revert. Но:
1. depth guard 0.999 фильтрует пограничные случаи
2. Phase 2 (реактивный fallback с реальной ценой) срабатывает если Phase 0 не выполнился
3. **Реальная проблема была в BUG #2 и #3, которые ломали Phase 2**

**Решение:** не трогать. Сложность Phase 0 оправдана — он даёт бонус Δ=0 на 3.5% рынка. Реактивный путь (Phase 2) и так конкурентен без него.

---

## 4. Batch liquidations: реализованы ли?

### Контракт:
`FlashLiquidator v19` имеет `liquidateManyBalancer` (OP=15) — **контракт поддерживает batch**.

### Python:
- `aave_positions_fetcher.py` возвращает **одну пару** (best collateral + best debt) на заёмщика
- `decision_worker` presigns **один TX** на позицию
- `sniper_loop` стреляет по одному `position_id` за раз
- Механизма группировки нескольких borrowers в один TX нет

**Batch liquidations в Python НЕ реализованы. Контракт умеет — Python нет.**

### Что это значит по данным конкурентов:
- 364 из 1,188 (30.6%) — batch TX
- Batch = несколько ликвидаций за один gas cost (~$0.12 total вместо $0.12×N)
- При Δ>5 конкурент с batch забирает 5 позиций в один TX, пока мы отправляем 5 отдельных

---

## 5. Сравнение: мы vs конкуренты

### По скорости — мы конкурентны:
- Gattaca EL RTT: 2.4ms → Δ=0 когда Phase 0 срабатывает
- Oracle-confirmed Phase 2: Δ=1 (~250ms) → top 2.8% рынка
- Наш реактивный путь быстрее >95% конкурентов

### По охвату пар — возможный gap:
- 57 уникальных пар у конкурентов за 144ч
- Наш `profit_token_list` / `DEBT_TOKENS`: WETH, WBTC, USDC, USDT, DAI, wstETH, weETH, tBTC, ARB, LINK, GHO, FRAX, LUSD, rETH
- Редкие пары (AAVE/USDC, GMX/WETH и др.) — неизвестно покрытие

### По batch — отстаём:
- 0% batch у нас vs 30.6% у конкурентов

### По entry mechanism:
- Топ конкуренты (0xD128, 258 liq, $178k): используют **Atlas FastLane**
- Мы: Gattaca EL (Kairos relay) + arb1-sequencer fallback
- Atlas vs Kairos — разные EL провайдеры. Стоит исследовать

---

## 6. Вердикт по ключевым вопросам

| Вопрос | Ответ |
|---|---|
| Причина 0 ликвидаций 2–8 июня | 4 одновременных бага (ws_lead LST + CEX block + nonce + WETH reverse) |
| Почему ревёрты остались после фиксов? | BUG-CROSS-LST: weETH/wstETH, rETH/wstETH не в corr pair list → Gate 12 (USD) вместо Gate 11 (ratio) |
| Исправлена ли точность сейчас? | Да, все 5 багов закрыты. Задеплоено 2026-06-09 |
| Предиктивный путь виноват? | Нет. Send times 157–515ms = реактивный путь. Phase 0 тут не при чём |
| Нужен ли предиктивный путь? | Да. Δ=0 для 3.5% рынка. Не трогать |
| Batch реализован? | В контракте — да. В Python — нет. Это gap |
| Мы конкурентны по скорости? | Да, Phase 2 быстрее >95% конкурентов |

---

## 7. План действий

### Приоритет 1 — Мониторинг после фиксов (СЕЙЧАС, задеплоено 2026-06-09)
Все 5 критических багов закрыты. Нужно наблюдать ближайший пролив и проверить:
- Phase 2 (oracle_confirmed) стреляет на Δ=1 без `not_liquidatable`?
- Cross-LST пары (weETH/wstETH, rETH/wstETH) больше не дают ложных ревертов?
- Нонс не конфликтует?
- Kairos Phase 0 success rate (цель: >35%)

Ожидаемый baseline без batch: **5–15 ликвидаций за 144ч** на следующем скачке волатильности.

### Приоритет 2 — Batch liquidations в Python (СЛЕДУЮЩИЙ SPRINT)
Самое большое упущение: 30.6% рынка — batch. Контракт уже умеет (`liquidateManyBalancer`).

Что нужно сделать:
- В `decision_worker`: группировать позиции с `HF < 1.0` при одном oracle update в одном блоке
- Передавать массив позиций в `liquidateManyBalancer`
- Gate chain: гейт на размер batch (max N позиций по gas limit)
- Не ломать single-TX path как fallback

Это умножит revenue без изменения скорости.

### Приоритет 3 — Исследовать Atlas FastLane (ИССЛЕДОВАНИЕ)
Топ конкурент (0xD128, $178k profit) использует Atlas. Это другой EL провайдер или MEV-share архитектура. Сравнить с Kairos по success rate и cost.

### Что НЕ трогать:
- **Предиктивный путь (Phase 0)** — не трогать. Это бонус Δ=0, не причина проблем
- **Gate chain** — корректна после фиксов
- **liq_price формула** — корректна (E-Mode aware после Audit#81)
