# Кейс: пропущенная ликвидация WBTC/USDT — GATE12s_svr / svr_applied_unknown

> **Дата аудита:** 2026-06-14
> **Источник сигнала:** дашборд (`/Users/tehnoezh/Documents/Radar/dashboard`) — экран пропущенных ликвидаций.
> **Конкурентная tx:** `0xd2e9b55f8247b481944da389507ed3b0a32bdd4d2a38e054d88aa076776b4f95`
> **Время события:** 2026-06-14 14:34:52 UTC
> **Вердикт:** гейт сработал **ПРАВИЛЬНО**. Это НЕ баг. Позицию забрал атомарный Atlas/OEV-бандл, который наш reactive-пайплайн структурно не мог опередить.

---

## 1. Факты из БД (сервер Ohio, `/opt/radar/db/liquidation_engine_v3.db`)

### `liq_gate_skips` id=12637 (наш скип)
| Поле | Значение |
|---|---|
| timestamp | 2026-06-14 14:34:50 UTC |
| path | A (scan_loop) |
| borrower | `0xCc01fECB0D4822d453DB4DF623c0530A97CC8ab7` |
| coll_symbol / debt_symbol | **WBTC / USDT** (WBTC — collateral) |
| gate | **GATE12s_svr** |
| skip_reason | **svr_applied_unknown** |
| hf | 0.99982931 |
| oracle_price | 63962.23 (WS-цена нового раунда) |
| liq_price | 63973.1495 |
| oracle_ratio | 0.99982931 |
| profit (pre_profit) | 4.9108 |
| precompute_age | — |
| ws_lead_ms | — |
| gate_to_skip_ms | 1.98 |

### `missed_liquidations` id=1121 (факт ликвидации конкурентом)
| Поле | Значение |
|---|---|
| timestamp (детект) | 2026-06-14 14:34:53 UTC |
| borrower | `0xCc01fECB0D4822d453DB4DF623c0530A97CC8ab7` |
| collateral / debt | WBTC / USDT |
| debt_usd | **102.74** (микро-позиция) |
| liq_price | 63973.1495 |
| liq_block | 473434382 |
| competitor | `0xd12810b19b596347a3afac206d3ca65d08594b3f` |
| competitor_gas_gwei | 0.030216 |

### Полная цепочка скипов по этому заёмщику (path A)
| Время UTC | oracle_price | ratio | Гейт / причина | Комментарий |
|---|---|---|---|---|
| 14:34:20 | $64 001.33 | 1.00044 | oracle_not_ready (+low_profit) | applied выше liq ✔ |
| 14:34:30 | $64 001.33 | 1.00122 | oracle_above_liq_confirmed | ✔ |
| 14:34:45 | **$64 001.33** | 1.00044 | oracle_above_liq_confirmed | **HTTP-подтверждённая (applied) цена выше liq** ✔ |
| 14:34:50 | $63 962.23 | 0.99982 | **GATE12s_svr / svr_applied_unknown** | наш скип |
| 14:34:53 | — | — | конкурент `0xd12810` ликвидировал | block 473434382 |

---

## 2. Серверный таймлайн WBTC SVR (journalctl `SVR_SCHED`)

```
14:34:30  scheduled WBTC round=117554 apply_in=27s (cutoff=30s baseline=$64051.17)
14:34:53  scheduled WBTC round=117555 apply_in=28s (cutoff=30s baseline=$64001.33)
14:34:57  UNLOCK WBTC (SecondaryRoundIdUpdated) → immediate apply check
14:34:57  APPLIED WBTC price=$63962.23 via=unlock → store+wake
```

Применённая (on-chain) цена WBTC до unlock'а = **$64 001.33** (видно как baseline round 117555 и как oracle_price в скипах 14:34:20/30/45). Она была **ВЫШЕ** liq_price $63 973.15 → Aave НЕ считал позицию ликвидируемой. Применённая цена упала до $63 962.23 только в момент **досрочного SVR-unlock**.

---

## 3. Почему гейт заблокировал — механика

WBTC — **Dual-aggregator (SVR) актив** (`config.DUAL_AGGREGATOR_ASSETS` ⊇ {WETH, WBTC, LINK, ARB, AAVE}). AaveOracle читает цену с задержкой `cutoffTime=30s`: «свежая WS-цена» ≠ «цена, которую Aave применяет для HF».

Код: `workers/sniper_gates.py:1511-1523` (Gate 12s, collateral-side):
```python
if (not is_debt_side and pos.liq_price > 0 and _oracle_p is not None
        and coll_symbol in SVR_AFFECTED_ASSETS):
    _applied_p = _get_applied_price(coll_symbol)   # get_applied_oracle_price(asset, TTL=1.0)
    _submit_applied_price_check_aio(coll_symbol)
    if _applied_p is None:
        _skip("svr_applied_unknown")               # ← сработало здесь
        _add_sniper_target(borrower, ttl=10)
        return False
    if _applied_p / pos.liq_price >= HF_EXECUTION_THRESHOLD:
        _skip("svr_price_not_applied")
        ...
```

В 14:34:50:
- WS-раунд $63 962.23 (ratio 0.99982) только что пришёл, но Aave его ещё не применил (cutoff).
- `_get_applied_price(WBTC)` → кэш холодный (`_APPLIED_PRICE_TTL=1.0s`, applied-store пишется только в apply-блок) → `None` → skip `svr_applied_unknown`.

**Важно:** даже с тёплым кэшем applied=$64 001.33 → applied_ratio 1.00044 ≥ 0.9997 → skip `svr_price_not_applied`. **Исход тот же.** Плюс сам WS-ratio 0.99982 не проходил строгий fire-порог `HF_EXECUTION_THRESHOLD=0.9997` (нужно <0.9997). По всем метрикам позиция не была чисто-стреляемой.

→ Fire в 14:34:50 = гарантированный revert `not_liquidatable`. **Гейт прав.**

---

## 4. Как конкурент её взял (и почему мы структурно не могли)

Конкурент `0xd12810b19b...` — Atlas/FastLane **OEV-searcher**. Он атомарно в одном бандле: `transmitSecondary` (применяет новую цену, эмитит `SecondaryRoundIdUpdated`) + `liquidate`. Цена становится «применённой» ровно внутри его транзакции. Наш `SVR_SCHED` увидел unlock-эвент только в 14:34:57 (лаг getLogs-полла 0.5s + toBlock) — уже после факта.

**Доказательство, что это НЕ системная течь гейта:**
- За 3 дня (с 2026-06-11) `svr_applied_unknown` сработал **ровно 1 раз** — этот кейс. Гейт практически никогда не блокирует.
- Реальная доминанта потерь по SVR-активам — проигрыш OEV-серчерам: **424 из 919 (46%)** miss'ов по {WBTC,WETH,ARB,LINK,AAVE} ушли двум известным OEV-адресам:
  - `0xd12810b19b596347a3afac206d3ca65d08594b3f` (169 WETH + 31 WBTC + 10 ARB)
  - `0x8888888881f14c72d1aee10be0011a261fec8886` (176 WETH + 23 WBTC) — vanity OEV-бот
- За 24h: **356 `via=apply` vs 26 `via=unlock`** → только ~7% ликвидаций идут через досрочный OEV-unlock; 93% применяются по детерминированному cutoff.

---

## 5. Предложенные фиксы (по возрастанию усилий)

### Фикс A — убрать «unknown» слепое пятно (дёшево; корректность + форензика)
**Проблема:** `_APPLIED_PRICE_TTL=1.0s` (`workers/sniper_gates.py:488`) делает applied-кэш `None` почти всё время между апплаями. Applied-цена — step-функция: меняется только в apply-событиях, которые `SVR_SCHED` и так детектит.
**Фикс:** хранить последнюю applied-цену валидной **до следующего round** (инвалидация по `AnswerUpdated`/round, который scheduler знает), а не протухать через 1s. Watchdog по heartbeat scheduler'а: если scheduler молчит дольше N — считать кэш недостоверным.
**Эффект:**
- `svr_applied_unknown` исчезает → остаётся честный `svr_price_not_applied` (корректный блок по applied>liq);
- убирается лишний async-RPC (`_submit_applied_price_check_aio`) на каждый borderline-тик;
- для **естественного cutoff-apply (93% объёма)** гейт мгновенно пропускает в apply-блок, не зависая на холодном кэше.
**Риск:** applied-цена устареет, если `SVR_SCHED` умрёт → митигируется watchdog'ом + инвалидацией по round.
**На исход OEV-кейсов НЕ влияет** (там applied всё равно выше liq).

### Фикс B — выигрывать ЕСТЕСТВЕННЫЕ apply (основной выигрываемый объём, ~93%)
93% ликвидаций применяются по детерминированному cutoff (block ts > event_ts + 30s) и **НЕ забандлены** с чужой ликвидацией — их можно брать предиктивно в apply-блок. `SVR_SCHED` (`workers/svr_apply_scheduler.py`) под это построен. Надо:
1. замерить реальный hit-rate scheduler'а: `applied_fired` → сколько из них мы реально fired и выиграли;
2. гарантировать свежий presign + nonce + gas headroom к `apply_ts`;
3. минимизировать лаг детекта apply (tight-poll 0.15s ок; рассмотреть прямой `getAssetPrice` в apply-блок).

### Фикс C — OEV-сегмент (стратегия, не патч)
~7% досрочных unlock + часть естественных перехватывают Atlas-серчеры. Выиграть их можно только участвуя в Atlas FastLane OEV-аукционе как solver. Но средний debt мал (WBTC avg $4386, ARB $688, этот кейс — $102.74). Решение по ROI: интегрироваться в Atlas или сознательно уступить сегмент.

---

## 6. Рекомендация
Конкретный miss — не баг, гейт отработал верно. Делать стоит:
1. **Фикс A** — дёшево, чистит форензику и слепое пятно, ускоряет 93% естественных apply.
2. **Фикс B-аудит** — там реальный выигрываемый объём.
3. **Фикс C** — отдельное стратегическое решение.

---

## 7. РЕАЛИЗАЦИЯ (2026-06-14) — Фиксы A и B сделаны; Atlas (C) отложен

### Фикс A — applied-цена как step-функция (реализован)
**Файлы:** `cache/price_cache.py`, `workers/sniper_gates.py`, `workers/svr_apply_scheduler.py`.
- `cache/price_cache.py`: добавлены heartbeat scheduler'а (`set_applied_scheduler_heartbeat`/`applied_scheduler_alive`) и per-asset окно неопределённости apply (`mark/clear/is_applied_uncertain`).
- `workers/sniper_gates.py`: `_get_applied_price` переписан. Вместо `TTL=1s`:
  - scheduler жив + актив не uncertain → доверяем store (backstop `_APPLIED_PRICE_VALID_SEC=90s`);
  - актив в окне apply → `None` (честный `svr_applied_unknown`, apply в процессе);
  - scheduler мёртв → деградация к `_APPLIED_PRICE_FALLBACK_TTL=2s` (async-fetch, как до фикса).
  - `_submit_applied_price_check_aio` теперь триггерит fallback-fetch только когда applied недоступна (не жжёт RPC при тёплом store).
  - `_APPLIED_SCHED_HEARTBEAT_MAX_SEC=10s`.
- `workers/svr_apply_scheduler.py`: heartbeat каждый виток; bootstrap-сидирование store; запись baseline в store на каждом новом раунде; warm-refresh store каждые `_WARM_REFRESH_SEC=5s` (Dual + LST, кроме pending); пометка uncertain когда `apply_ts` прошёл, но цена не подтверждена; снятие uncertain на apply/timeout; финальный подсев store на timeout.

**Эффект на этот кейс:** в 14:34:50 scheduler жив, WBTC НЕ uncertain (apply_ts 14:34:57 был в будущем), store тёплый = $64 001.33 → `_get_applied_price` вернёт $64 001.33 → applied_ratio 1.00044 ≥ 0.9997 → **`svr_price_not_applied`** (честный корректный блок) вместо `svr_applied_unknown`. Fire по-прежнему не идёт (позиция реально не applied-ликвидируема) — но форензика честная и слепое пятно закрыто. Для 93% естественных apply гейт теперь мгновенно пропускает в apply-блок.

### Фикс B — выигрывать естественные apply (реализован, частично аудит)
- `cache/price_cache.py`: `notify_attack_refresh(asset)` — публичный pre-warm только attack_refresh-канала (без пробуждения scan_loop на fire).
- `workers/svr_apply_scheduler.py`:
  - **pre-warm** liq_price/presign за `_PREWARM_LEAD=2s` до `apply_ts` (для WETH — и LST-композиты) → scan_loop в apply-блок стреляет по свежему presign;
  - **инструментация hit-rate**: новые счётчики `_stats` (`warm_refreshed`, `uncertain_windows`, `prewarms`) + периодический лог `[SVR_SCHED] stats=...` каждые `_STATS_EMIT_SEC=300s`.
  - apply-detect лаг уже минимален (tight-poll 0.15s + прямой `getAssetPrice` в apply-блок) — без изменений.
  - apply-wake уже будит оба канала (scan_loop + attack_refresh через `notify_update`) — подтверждено, изменений не требует.
- **Остаётся (аналитика, не код):** корреляция `[SVR_SCHED] stats` с `missed_liquidations`/`liq_gate_skips` на дашборде для замера реального win-rate по естественным apply.

### Тесты
- `tests/test_svr_apply_fixes.py`: +класс `TestAppliedPriceStepFunction` (4 теста: step-функция при живом scheduler, блок в окне uncertain, деградация при мёртвом scheduler, roundtrip helpers).
- Прогон: **23/23 SVR-теста зелёные**; 137 sniper/gate/price-тестов зелёные. (2 падения в `TestHappyPath` — пред­существующие, падают и на чистом дереве, не связаны с SVR.)

### Деплой
Не задеплоено. Изменения только локально в `liquidation_engine_v3/`. Деплой — отдельным шагом по подтверждению.
