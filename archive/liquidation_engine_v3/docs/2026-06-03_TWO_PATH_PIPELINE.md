# Три триггера, два пути исполнения

> 2026-06-06 | Полное описание всех активных путей в production v3

---

## Три триггера

| Триггер | Источник | Что происходит |
|---------|----------|----------------|
| **A** | `price_cache` обновляется (WS Chainlink, CEX, HTTP-confirmed) | `notify_update` → `_scan_loop` просыпается |
| **B** | `debt_burn_scanner` видит `Transfer(to=0x0)` на variableDebtToken | `PRIORITY_HOT` → requeue → breakdown → `notify_update` → `_scan_loop` |
| **D** | `sequencer_feed` видит oracle keeper TX в mempool | `set_oracle_pending` + `notify_oracle_event` → `_run_pre_event_fast_lane` |

Триггер B — не отдельный fire path. Это ускоренный путь через `_scan_loop`, без oracle зависимости (debt burn = on-chain подтверждение).

---

## Два fire path

### Fire Path A — `_scan_loop` (Триггеры A и B)

```
Триггер A:
  price_worker WS AnswerUpdated → oracle_price_cache обновляется
  OR cex_price_worker Binance → price_cache обновляется
  OR price_worker HTTP confirmed → both caches
  → notify_update(asset)

Триггер B (BURN_SCAN):
  debt_burn_scanner: Transfer(from=borrower, to=0x0) на variableDebtToken
  → PRIORITY_HOT requeue → breakdown → notify_update(asset)
  (on-chain repayment = oracle confirmation не нужна)

T = 0ms   _scan_loop просыпается
T = ~1ms  Берёт позиции из watchlist_cache по активу
          Прогоняет Gate chain (_try_execute_aio):
            Gate 12b: блокирует если oracle WS опережает HTTP (BUG-12 fix)
            Gate 12 (GATE10a): если oracle_pending → Phase 0 (Gattaca EL)
            Gate 12 (normal): если oracle_confirmed → standard fire

T = ~2ms  Если Phase 0 (GATE10a): берём presigned TX → Gattaca EL
          Если standard (oracle_confirmed): строим TX → broadcast

T = ~3ms  Gattaca EL submit (если profit ≥ GATTACA_MIN_PROFIT_USD=$3)
          OR arb1-sequencer direct (если profit < $3)
```

**GATE10a (Phase 0)** — срабатывает внутри `_scan_loop` при `is_oracle_pending=True`:
- Для **некорр пар**: `oracle_pending_p / liq_price < PRE_EVENT_FIRE_DEPTH_GUARD=0.995`
- Для **корр пар**: `(pending_p / debt_oracle_p) / corr_ratio_liq < PRE_EVENT_CORR_RATIO_DEPTH_GUARD=0.990`
- Оба проверяют `_presign_cache.has_any(borrower)` и `not _pre_event_state.is_blocked`
- Log: `[SNIPER] PRE_EVENT_FIRE_AIO` (некорр) / `[SNIPER] PRE_EVENT_FIRE_CORR` (корр)

### Fire Path D — `_run_pre_event_fast_lane` (Триггер D)

Запускается `notify_oracle_event` из `sequencer_feed` когда обнаружена oracle keeper TX.

Tracked oracle feeds: `weETH_ETH`, `wstETH_ETH`, `rETH_ETH` + потенциально другие.

```
T = 0ms    sequencer_feed: oracle keeper TX в sequencer mempool
           set_oracle_pending(asset) + set_oracle_pending_price(asset, new_price)
           notify_oracle_event(asset) → _run_pre_event_fast_lane просыпается

Фаза 0 [path_a] — pre-event fire:
T = ~1ms   Собирает candidates из watchlist_cache
           Gate chain _try_execute_aio (oracle_confirmed=False)
             GATE10a: если conditions met → _pre_event_fire = True
T = ~2ms   Берём presigned TX (sign = 0ms)
T = ~3ms   Gattaca EL submit → RTT 2.4ms
T = ~5ms   Kairos принял TX
           Kairos ставит наш TX ПОСЛЕ oracle TX в блоке N (ordering)

T = ~764ms  Oracle TX включён в блок N
            Наш TX — в том же блоке N (если Kairos упорядочил корректно)
            ─ УСПЕХ: ликвидируем в блоке N
            ─ ПРОВАЛ: если Kairos не упорядочил → наш TX раньше oracle → REVERT (93% fail rate при конкуренции)

Фаза 2 [path_b] — oracle_confirmed fire:
T = 2ms → 764ms   Каждые 15ms: eth_getTransactionReceipt(keeper_tx_hash)
T = ~764ms  Receipt пришёл → oracle точно в блоке N
            Для каждого candidate:
              is_executing = True? → Path A уже стрелял → SKIP
              is_executing = False? → fire через Gattaca EL → блок N+1

T = ~767ms  Gattaca EL submit
T = ~935ms  TX в блоке N+1
            ─ УСПЕХ: oracle 100% подтверждён, revert невозможен
            ─ МИНУС: блок N+1, не N
```

---

## Взаимодействие путей

```
GATE10a сработал (Phase 0):
  T=3ms: Path A fires → is_executing=True
  T=764ms: Path D Phase 2 → видит is_executing=True → SKIP
  Итог: один выстрел в блоке N (риск Kairos ordering)

GATE10a не сработал (нет presign / depth guard / oracle down):
  T=3ms: Path A → GATE10a не прошёл → не стреляет
  T=764ms: Path D Phase 2 → is_executing=False → fire
  Итог: один выстрел в блоке N+1 (без риска)

Path A стрелял, Kairos revert (93% fail при конкуренции):
  T=3ms: Path A fires → is_executing=True
  T=764ms: Path D Phase 2 → видит is_executing=True → SKIP
  T=937ms: REVERT → clear_execution, cooldown на заёмщика
  Следующий trigger: _scan_loop retry (oracle уже confirmed)

BURN_SCAN (on-chain repayment):
  T=0ms: debt_burn_scanner → PRIORITY_HOT → breakdown
  T=~100ms: breakdown подтверждает HF < 1.0
  T=~101ms: notify_update → _scan_loop fires
  Особенность: PRIORITY_HOT bypass CASCADE_MIN_PROFIT_USD filter
  Итог: единственный path без oracle dependency
```

---

## Статус по типам пар (post-fixes 2026-06-06)

| Тип пары | Trigger A (_scan_loop) | Trigger D Phase 0 | Trigger D Phase 2 |
|----------|------------------------|-------------------|-------------------|
| WETH/USDC, WETH/USDT | ✅ oracle_confirmed path | ✅ GATE10a некорр | ✅ N+1 fallback |
| weETH/WETH, wstETH/WETH | ✅ oracle_confirmed path | ✅ GATE10a корр (BUG-11 fix) | ✅ N+1 fallback |
| weETH/wstETH | ✅ oracle_confirmed path | ✅ GATE10a корр (BUG-11 fix) | ✅ N+1 fallback |
| WETH/wstETH (reverse corr) | ✅ oracle_confirmed path | ✅ GATE10a корр (BUG-11 fix) | ✅ N+1 fallback |

**Известные ограничения:**
- Kairos ordering fail rate ~93% при конкуренции → Phase 0 часто REVERT → Phase 2 как основная надёжная стратегия
- sequencer_feed отслеживает только `weETH_ETH`, `wstETH_ETH`, `rETH_ETH` → для WETH/USDC oracle TX не детектируется → только Path A trigger

---

## Latency из Canary G (2026-06-03, Ohio)

| Точка | ms |
|-------|----|
| Sequencer feed lead p50 | 1172ms до блока |
| Gattaca RTT | 2.4ms |
| Oracle receipt p50 (Probe E) | 764ms |
| Inclusion p50 (Probe B) | 168ms |
| Mechanical floor v3 | 2.8ms |
