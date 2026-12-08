# Дизайн: общий «защитный слой гейтов» для не-Aave протоколов (Safety Gate Floor)

> **Тип:** ADR / design-doc. **Дата:** 2026-06-17 (сессия Phase B).
> **Контекст:** [[2026-06-17_COMPOUND_COLDSTART_FALSE_FIRE_INCIDENT]] — Compound стрелял по здоровым позициям
> (cold-start HF от холодных цен), потому что его тонкий `try_execute_compound` НЕ имеет защит, которые есть
> в Aave-цепочке `_try_execute_aio` (Gate 12b unseeded-price, Gate 9 stale, Gate 0② circuit-breaker, …).
> **Референс гейтов:** `docs/AAVE_PIPELINE_FULL_SCHEMA.md §5`.

---

## 0. ИНВАРИАНТ #1 — Aave НЕ ТРОГАЕМ (hard rule)

Живой Aave-путь **заморожен** и не подлежит изменению этим проектом:
- `workers/sniper_gates.py::_try_execute_aio` (2164 стр., ~40 ранних return, battle-tested, ловит деньги),
  `_try_execute_batch_aio`, вся confirmation-машинерия в `cache/price_cache.py`, `attack_window_refresh_worker`.
- `core/adapters/aave_adapter.py` продолжает делегировать в `_try_execute_aio` **verbatim**.

**Мы не извлекаем гейты ИЗ Aave.** Мы строим РЯДОМ переиспользуемый слой, который кодирует *уроки* Aave и
который потребляют ТОЛЬКО новые протоколы (Compound/Morpho/Fluid). Aave в новый слой не входит и о нём не знает.
Любой PR, меняющий перечисленные Aave-файлы ради этого слоя — отвергается.

Проверка инварианта: новый слой не импортирует `sniper_gates`; `AaveAdapter.try_execute` остаётся как есть;
baseline-тесты Aave (223/2) байт-идентичны.

---

## 1. Принцип

Aave решил класс «ложный fire от незрелых/несвежих данных» 16-звенной цепочкой. Эти защиты делятся на 3 класса
(см. §2). **Универсальные (🟢) и параметризуемые (🟡)** выносятся в общий `SafetyGateFloor`, через который
проходит гейт КАЖДОГО не-Aave адаптера ДО протокол-специфичной логики. **Протокол-специфичные (🔴)** остаются
в адаптере. Aave продолжает использовать собственную цепочку (дублирование с 🟢 безвредно — Aave туда не ходит).

```
              ┌─ AaveAdapter.try_execute ──► _try_execute_aio (16 гейтов, FROZEN)   ← не трогаем
ProtocolAdapter
              └─ <New>Adapter.try_execute ─► SafetyGateFloor.check(adapter,…)  ← 🟢🟡 общие
                                              └─ если PASS ─► адаптер-специфика (🔴) ─► fire
```

---

## 2. Таксономия гейтов (раскладка Aave → слой)

| Aave gate (schema §5) | Класс | Куда едет |
|---|---|---|
| Gate 0① is_executing, 0③ per-borrower cooldown | 🟢 | SafetyGateFloor |
| Gate 0② contract_revert_blocked (N not_liq→5min/6h zombie, inclusion<0) | 🟢 | SafetyGateFloor (**circuit-breaker** — критично) |
| **Gate 12b / FIX-2.2** «незасеянная цена (0.0) блокирует; confirmed < liq×thr» | 🟢 | SafetyGateFloor (**price-seeded/freshness** — корень бага) |
| Gate 9 STALE_BLOCK (liq_price age > 120s) | 🟢 | SafetyGateFloor (**stale-data**) |
| Gate 8 DRIFT GUARD (Δdebt_price > 2%) | 🟢 | SafetyGateFloor |
| Gate 5 PROFIT/DUST | 🟢 | SafetyGateFloor (у Compound уже есть est_profit-гард) |
| (новое, из инцидента) **warmup-guard** — не стрелять пока кэш цен холодный | 🟢 | SafetyGateFloor |
| (новое) **price-sanity** — WETH<$100 / стейбл∉[0.5;2] → блок | 🟢 | SafetyGateFloor |
| Gate 12 oracle-порог `price/liq ≥ 0.9997` + ws_lead bypass | 🟡 | Floor, данные через seam |
| on-chain `isLiquidatable` confirm (Compound-only B9) | 🟡 | Floor, seam (уже есть `is_liquidatable_now`) |
| Gate 0①b SWEEPER (onchain_hf<1 ≥2 блока) | 🟡 | Floor, seam (у Compound есть fire_sweeper) |
| Gate 11 corr-pair LST-ratio | 🔴 | остаётся в адаптере (если у протокола есть corr-пары) |
| Gate 12s SVR/DualAggregator applied-price | 🔴 | адаптер (у Compound = `Comet.getPrice`, B9 fix#2) |
| Gate 1/2 availability/pool-depth (aave_utilization_monitor) | 🔴 | адаптер |
| Gate 6/7 precompute/presign | 🔴 | адаптер (calldata считает флеш сам) |

---

## 3. Архитектура

### 3.1 Где живёт
- `core/gates/safety_floor.py` — `SafetyGateFloor.check(adapter, borrower, pos, ctx) -> GateResult`
  (PASS | SKIP(reason) | WAKE-requeue). Pure-in-memory, без await внутри проверок (паттерн Aave: < 2ms).
- `core/gates/circuit_breaker.py` — общий, ключ `(protocol, borrower)`: классификация revert
  (not_liquidatable / contract_revert / oog), окна и блоки как Gate 0②. Питается из receipt-пути по `path`.
- `core/gates/price_freshness.py` — общий сервис «цена засеяна и свежа»: обёртка над тем, что адаптер
  считает confirmed-ценой (для Aave-стиля это `_last_http_confirmed_price`; для Comet — `comet_price_cache`
  свежести + наличие).

### 3.2 Seam'ы (что адаптер обязан предоставить слою)
Расширяем `ProtocolAdapter` (новый mixin `SafetyGateProvider`, опциональный — Aave его НЕ реализует):

```python
class SafetyGateProvider:
    def confirmed_price(self, sym) -> float | None      # засеянная/подтверждённая цена (None=не готова)
    def price_is_fresh(self, sym, now) -> bool           # свежесть/подтверждённость (→ Gate 12b)
    def price_sane(self, sym, p) -> bool                 # санити-бэнд (→ price-sanity)
    def liq_trigger_price(self, pos) -> float            # уже есть в base
    def position_fresh(self, pos, now) -> bool           # возраст записи/liq_price (→ Gate 9)
    def is_liquidatable_onchain(self, borrower) -> bool|None   # уже есть (compound is_liquidatable_now)
    def engine_warm(self) -> bool                        # глобальная готовность кэша цен (→ warmup)
```

Слой вызывает только эти методы → знает про конкретный протокол ноль. Compound реализует их поверх
`compute_live_hf` / `comet_price_cache` / `is_liquidatable_now`.

### 3.3 Порядок проверок в SafetyGateFloor (дешёвые→дорогие, паттерн Aave)
```
0. is_executing / cooldown / circuit_breaker(protocol,borrower)      ~0ms
1. engine_warm()  иначе SKIP "warmup"                                ~0ms
2. confirmed_price(sym) is None / not price_is_fresh → SKIP "price_unseeded"   ← cold-start fix
3. not price_sane(sym,p) → SKIP "price_insane"
4. not position_fresh(pos) → SKIP "stale"                            (Gate 9)
5. profit/dust                                                       (Gate 5)
6. oracle-порог: price/liq_trigger ≥ THRESHOLD → SKIP (если не sweeper/confirmed)   (Gate 12)
7. (опц.) is_liquidatable_onchain() is False → SKIP "onchain_not_liq"  ← финальный backstop
PASS → адаптер-специфика (🔴) → claim/nonce/sign/fire
```

Sweeper-исключение (onchain_hf<1, ≥2 блока, свежий) — обходит 2/6/7 как у Aave Gate 0①b, экономические остаются.

---

## 4. Интеграция Compound (пример первого потребителя)
- ✅ `compound_gate.try_execute_compound` зовёт `SafetyGateFloor.check(...)` сразу после выбора fire-кандидата,
  ПЕРЕД экономическим гардом. Price-гейты применяются и к sweeper-пути (его `onchain_hf` мог быть выведен из
  cold-start false-записи); `is_sweeper=True` обходит только stale-гейт.
- ✅ `CompoundAdapter(ProtocolAdapter, SafetyGateProvider)`. `engine_warm()` = WETH+USDC сэмплены в
  `comet_price_cache`. `price_is_fresh` = `comet_price_cache` свежесть И sane(`confirmed_price`=comet-basis).
- ✅ **verify_liquidatable → fail-CLOSED** в `_build_records` (публикуем только on-chain-подтверждённые
  isLiquidatable; на RPC-сбое — НЕ публикуем) + warmup-guard `_prices_warm()` (WETH sane) в scan-воркере.
- ✅ Circuit-breaker фидится из `receipt_collector` (compound-guarded). Per-borrower + protocol-global.
- ⬜ Borderline-floor для on-chain confirm (B9): пока остаётся как есть; ужесточение «confirm обязателен при
  `price_is_fresh==False`» не требуется — Floor уже блокирует не-свежую цену ДО confirm.

---

## 5. Порядок внедрения

> **СТАТУС 2026-06-17:** шаги 1–5 ✅ РЕАЛИЗОВАНЫ И ОТТЕСТИРОВАНЫ (не задеплоено, Compound остаётся OFF).
> `core/gates/{circuit_breaker,price_sanity,safety_floor}.py`; `tests/test_safety_floor.py` 16/16;
> полный suite 239 passed / 2 known-fail; `import main` OK; Aave байт-идентичен.

1. ✅ `circuit_breaker.py` (+ **protocol-global** правило 10/60s→5min: ловит кросс-заёмщиковый залп, чего
   per-borrower не ловит) + `price_sanity.py` (вместо `price_freshness.py` — границы правдоподобия) +
   `engine_warm` через seam. Самостоятельные, покрыты юнит-тестами.
2. ✅ `safety_floor.py` + `SafetyGateProvider` seam (в `core/gates/safety_floor.py`, НЕ в `base.py` —
   CompoundAdapter наследует `(ProtocolAdapter, SafetyGateProvider)`; Aave не наследует).
3. ✅ seam в `CompoundAdapter` (`confirmed_price`/`price_is_fresh`/`engine_warm`/`position_fresh`); `check()`
   врезан в `compound_gate.try_execute_compound` перед экономикой. Circuit-breaker фидится из
   `receipt_collector` **compound-guarded** хуком (`path.startswith("protocol_")` → Aave no-op).
4. ✅ `verify_liquidatable` → fail-CLOSED в `_build_records` + warmup-guard (`_prices_warm`) в `compound_scan_worker`.
5. ✅ Юнит-тесты (cold-start→warmup, unseeded/insane price, stale, circuit-breaker per-borrower + global burst,
   sane-bounds) + smoke на реальном `CompoundAdapter` (cold-start→warmup, $1→блок, залп→protocol_burst, warm→ok).
6. ⬜ Только после деплоя + газа на операторов (~$0.88 осталось) — повторное включение Compound
   (`SUPPORTED_PROTOCOLS=["aave","compound"]`).
7. ⬜ Morpho/Fluid подключают тот же слой бесплатно (реализуют `SafetyGateProvider`).

**Отклонения от плана (зафиксировано):**
- `price_freshness.py` → реализован как `price_sanity.py` (свежесть живёт в адаптерном seam `price_is_fresh`
  через `comet_price_cache`; общий модуль отвечает только за протокол-агностичные границы правдоподобия).
- seam `SafetyGateProvider` — в `core/gates/safety_floor.py`, а не в `base.py` (mixin, который наследует
  только не-Aave адаптер — чище для Инварианта #1).
- on-chain confirm (шаг 7 цепочки §3.3) оставлен в `compound_gate` (B9-FIX, borderline+fast arb1), НЕ в Floor —
  у него своя latency-настройка; Floor отвечает за data-quality гейты, которых у Compound не было.

---

## 6. Нон-голы / риски
- **НЕ** переносим Aave-специфику (corr/Balancer/SVR/availability) в общий слой — она не обобщается.
- **НЕ** трогаем Aave-цепочку (Инвариант #1).
- Дублирование логики между Aave-цепочкой и Floor — осознанное и безвредное (разные кодовые пути).
- Риск: seam'ы должны быть pure/быстрые (< пары ms) — никаких синхронных RPC внутри Floor, кроме явного
  опц. on-chain confirm на шаге 7 (как B9: быстрый arb1 ~34ms, timeout+fail-open, только в borderline).
