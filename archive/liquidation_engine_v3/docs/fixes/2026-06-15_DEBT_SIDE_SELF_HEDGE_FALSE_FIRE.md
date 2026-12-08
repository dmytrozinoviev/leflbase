# FIX — Ложный debt-side выстрел: самохеджированный актив (залог == долг)

**Дата:** 2026-06-15
**Триггер:** выстрел #658, заёмщик `0x70cd2bD318600AE1274ce7c101dF240cbE9a3A15`, пара WBTC→WETH (path_b), revert `not_liquidatable`, inclusion=−562ms.

---

## 1. Что произошло (факты с сервера и БД)

```
12:09:39  бот РЕСТАРТ (RPC connected, PROTO_STATE resumed)
12:09:41  SVR_SCHED armed (5 Dual feeds), seed applied-store
12:09:43  HF_DEBT WETH↑ 0x70cd collateral=WBTC debt_hf=0.9742 debt_liq=$1716.05 current=$1761.57 prev=1.0100
12:10:25  SNIPER_FAST oracle_confirmed[receipt] WETH price=1761.5728 round=163358 → fired=1 (path_b, oracle_confirmed=True)
12:10:26  FIRE 0x70cd WBTC/WETH path_b HF=0.9742 profit=$1.57 send=286ms total=412ms
12:10:33  REVERT not_liquidatable gas=27946 inclusion=-562ms block=473743377
12:10:47  POSITIONS breakdown HF=1.040 new liq=$1591.79 (-4.0%)
12:10:54  (≈) раунд WETH 163358 фактически применился в AaveOracle
12:11:01  HF_BATCH HF=1.040 → watchlist (MAINTAIN)
12:11:07  SVR_SCHED scheduled WETH round=163359 baseline=$1761.57   ← первый WETH-раунд, что увидел scheduler
12:11:33  SVR_SCHED APPLIED WETH price=$1762.64
```

forensic (execution_attempts id=658): `path=path_b`, `oracle_price_at_send=1761.57`,
`liq_price_at_send=1716.05`, `oracle_gate_ratio=1.0265`, конкурента нет.

### Решающий факт
В 12:11:01 — **после** применения раунда WETH 163358 (WETH=1761.57 уже on-chain) —
реальный Aave-HF был **1.040** (позиция безопасна). Значит позиция **никогда не была
ликвидируема** при этой цене WETH. Наш `debt_liq_price=1716.05` был **неверным**
(реальный порог WETH ≈ 1761.57×1.040 ≈ $1832, фактически — недостижим, см. §3).

`inclusion=−562ms` — обманка: `receipt_collector.py:961-968`
`inclusion_ms = (block.timestamp − sent_at)×1000`, а `block.timestamp` в Arbitrum —
целые секунды → шум ±1000ms. Эвристика «incl<0 → oracle-гонка» дала ложную метку.
Это **не** oracle-гонка.

---

## 2. Состав позиции (on-chain getUserReserveData)

getUserAccountData: totalCollateral=$118.82, totalDebt=$87.45, **LT(бленд)=76.78%**, HF=1.0398.

| Актив | Коллатерал | Долг |
|------|-----------|------|
| WETH | 0.02652 (~$46.7) | 0.02124 (~$37.4) |
| WBTC | 0.000654 (~$43.3) | 0.000754 (~$49.9) |

**Заёмщик держит WETH и WBTC одновременно в залоге И в долге** (зацикленная /
самохеджированная позиция). Это ломает базовое допущение debt-side модели.

---

## 3. Корень: модель считает залог неизменным относительно цены долга

`services/aave_positions_fetcher.py:354-375`:
```python
total_collateral_adjusted = hf * total_debt_usd            # Σcoll×LT (Aave applied), снимок
other_debt_usd = max(0.0, total_debt_usd - debt["usd"])    # debt["usd"] = tokens×get_price (НАШ базис)
debt_liq_price = max(0.0, (total_collateral_adjusted - other_debt_usd) / debt_tokens)
```

Алгебраически это `P_liq = P_cur + (Σcoll×LT − total_debt)/debt_tokens` — решение
«при какой цене WETH HF=1», **держа Σcoll×LT постоянным**. Допущение: при росте WETH
растёт только WETH-долг. Но WETH здесь **ещё и залог** → при росте WETH растёт и залог,
и эффекты почти полностью **взаимогасятся**.

### Правильная (нетто) чувствительность
Для актива долга A, который держится и в залоге (и/или его co-moving семейство):
```
P_liq = P_cur + (Σcoll×LT − total_debt) / net
net   = debt_tokens_A − Σ_{c co-moves with A} coll_tokens_c × (price_c/price_A) × LT_c
```
Для одного и того же актива (c==A): вклад `coll_tokens_A × LT_A`.

### Числа этого кейса
```
coll_WETH × LT_WETH = 0.02652 × 0.78 = 0.02069
debt_WETH           = 0.02124
net                 = 0.02124 − 0.02069 = 0.00055      ← почти ноль
```
Старый знаменатель `debt_tokens=0.02124`, правильный `net=0.00055` →
**переоценка чувствительности к WETH в ~38×**. Позиция практически нечувствительна к
цене WETH (самохедж) → реальный WETH-порог огромен/недостижим → Aave HF держался 1.040
и до, и после применения раунда. Модель, «забыв» про WETH-залоговую ногу, выдала тесный
заниженный `debt_liq_price=1716.05` → `debt_hf=0.974` → ложный выстрел.

### Вторично: смешение базисов
Числитель (`hf×total_debt_usd`) — Aave-applied; `other_debt_usd` (через `get_price`,
строка 323) — наш опережающий базис. В оракульном окне добавляет ошибку. Главный убийца —
самохедж, но базис тоже чистим (нетто-форма убирает явное вычитание `other_debt_usd`).

---

## 4. Почему промолчали страховки

1. **GATE9 (stale_liq_price)** — порог 120s, liq_price был ~44s «свежий» (пересчитан на
   рестарте). 44s < 120s → пропустил. Но значение было структурно неверным, не просто старым.
2. **SVR-apply гейт** — бот рестартовал в 12:09:39, `svr_apply_scheduler` на холодном
   старте **пропустил раунд WETH 163358** (первый WETH — 163359 в 12:11:07). Раунд не попал
   в `pending` → `mark_applied_uncertain("WETH")` не взвёлся. Но даже сработай он — проверяет
   цену WETH, а не multi-leg HF → фантом всё равно прошёл бы.
3. **`oracle_confirmed=True` (path_b)** — receipt подтвердил раунд НА АГРЕГАТОРЕ, что для
   Dual/SVR-фида ≠ применение в Aave (лаг cutoff=30s). Дало ложную уверенность. Вторично.
4. **Debt-side ветка гейта НЕ имеет on-chain HF верификации** (в отличие от corr-ветки
   `corr_deep_unverified`). Ground-truth HF=1.040 остановил бы выстрел, будь проверка.

---

## 5. Применённые фиксы

### FIX-A — нетто-экспозиция в debt_liq_price (`aave_positions_fetcher.py`)
Знаменатель чувствительности = `debt_tokens − Σ co-moving collateral tokens × (price_c/price_A) × LT_c`.
При `net ≤ ε` → `debt_liq_price=0.0` (актив над-хеджирован, debt-side триггера нет).
Нетто-форма заодно убирает смешение базисов (`other_debt_usd` больше не вычитается явно).
Нормальные позиции (актив долга не в залоге, нет co-moving) не меняются: `net=debt_tokens`.

### FIX-C — on-chain HF verify в debt-side ветке гейта (`sniper_gates.py`)
Зеркало `corr_deep_unverified`: перед debt-side fire требуем свежий `onchain_hf<1`
(getUserAccountData = ground truth) ИЛИ borderline-кэш<1.0; иначе запускаем фоновый
getUserAccountData и блокируем (`debt_deep_unverified` / `debt_deep_not_liq`).
Sweeper (подтверждённый on-chain HF<1 ≥2 блока) и так обходит весь oracle-блок.
Стоимость ~5-10ms только на первом выстреле холодной позиции; горячие (attack_refresh
сеет onchain_hf) проходят мгновенно.

### НЕ применено (сознательно)
- **Добавление `("WBTC","WETH")` в `CORRELATED_DEBT_SIDE`** — FIX-A исправляет саму
  математику; routing в corr-ветку **обошёл бы** исправленный `debt_liq_price` и для
  смешанных позиций мог бы повторно дать ошибку через `corr_ratio_liq`. FIX-A+FIX-C
  покрывают намерение этого пункта корректнее и общее.
- **Переименование метки дашборда** «oracle-гонка» — это код дашборда, вне движка;
  отмечено отдельно (метрика inclusion<0 на целых секундах block.timestamp недостоверна).

---

## 6. Открытый вопрос (на будущее)
Сколько ещё watchlist-позиций держат один актив и в залоге, и в долге (зацикленные
стратегии)? Оценить масштаб устранённых ложных debt-side выстрелов — запрос по БД/он-чейн
на пересечение reserve aToken>0 && variableDebt>0 по одному символу.
