# V3 Master Architecture

> **Дата:** 2026-06-02
> **Статус:** УТВЕРЖДЁН — основной архитектурный документ v3
> **Заменяет:** `2026-06-02_V3_ARCHITECTURE_PLAN.md` + `2026-06-02_SNIPER_LOOP_REFACTOR_PLAN.md`

---

## Цель

Построить liquidation engine v3 правильно с нуля:
- **Читаемый** — каждый модуль делает одно дело, помещается в голове
- **Быстрый** — hot path без GIL contention, gate chain < 2ms вместо текущих 222ms
- **Надёжный** — все battle-tested фиксы v2 сохранены 1-в-1

---

## Ключевые числа (зачем вообще менять)

Из production-отчёта v2 (`report_2026-06-02_after_restart.txt`):

```
Gate chain (pure in-memory, должен быть <2ms):   реально 222–409ms   ← GIL wait
send p50 (wake → broadcast):                      343ms               ← ~330ms потери на GIL
Конкурент min_ahead:                              250ms               ← мы проигрываем
```

В asyncio hot path: gate chain < 2ms, send p50 ~15ms → обгоняем конкурента на ~80ms.

---

## Принцип разделения COLD / HOT

```
COLD PATH — threads (I/O-bound RPC, GIL отпускается при каждом вызове)
  Пишут в:  watchlist_cache, borrowers_queue, positions_queue, DB
  Трогать не нужно — и так работает правильно

HOT PATH — единый asyncio event loop (один OS-тред, нет GIL вообще)
  Читают из: watchlist_cache (GIL-atomic dict reads — безопасно)
  Пишут в:   oracle_price_cache, price_cache, execution_state
```

Граница: threads только **пишут** в watchlist_cache, asyncio только **читает**.
При добавлении новой позиции из breakdown: `loop.call_soon_threadsafe(callback)`.

---

## Целевая файловая структура

### HOT PATH (новые / переписанные файлы)

```
workers/
  sniper_state.py        # Shared state: account, presign_cache, contracts, locks
  sniper_oracle.py       # Oracle detection: price_feed, oracle_logs, sequencer_feed,
                         #   _oracle_poll_and_fire, _oracle_poll_sentinel
  sniper_gates.py        # Gate chain: async _try_execute() + все 16 гейтов
  sniper_broadcast.py    # Fire: async _fire_async(), aiohttp sessions, keepalive
  sniper_loop.py         # Точка входа: asyncio.run(hot_main()), wiring
```

### COLD PATH (без изменений от v2)

```
workers/
  position_breakdown_worker.py   # Multicall3, liq_price, presign calldata
  hf_batch_worker.py             # HF batch, watchlist admission
  position_refresh_worker.py     # Watchlist refresh tiers
  attack_window_refresh_worker.py
  interest_accrual_scanner.py
  near_cascade_monitor.py
  dex_liquidity_worker.py
  aave_utilization_monitor.py
  ...все остальные workers без изменений
```

---

## Детальная схема HOT PATH

```
asyncio event loop (один тред)
══════════════════════════════════════════════════════════════

sniper_oracle.py
  ┌── price_feed_loop()
  │     AsyncWeb3 WS AnswerUpdated
  │     → update_oracle_price() + update_price()   [sniper_state]
  │     → inline hf_check()                        [было: отдельный тред hf_worker]
  │     → await _scan_watchlist(asset, price)       [было: notify → wait → тред]
  │
  ├── oracle_logs_loop()
  │     await get_logs(toBlock=N-2, every 250ms)
  │     → set_onchain_round_seen()                  [sniper_state]
  │     → await _scan_watchlist(asset, price)
  │
  ├── sequencer_feed_loop()
  │     asyncio websockets → decode OCR2 binary
  │     → set_oracle_pending()
  │     → asyncio.create_task(_oracle_poll_and_fire(...))
  │
  ├── _oracle_poll_and_fire(asset, ...)   [Phase 2 fast lane]
  │     await get_logs(toBlock=N-2, every 15ms)
  │     → set_onchain_round_seen()
  │     → await _try_execute(borrower)   [sniper_gates]
  │
  └── _oracle_poll_sentinel(asset, ...)
        await latestRoundData() every 15ms
        → set_onchain_round_seen()
        → asyncio notify

sniper_gates.py
  └── async _try_execute(borrower, pos, asset, ...)
        Gate 0:  exec guards          (is_executing, revert_blocked, cooldown)
        Gate 1:  availability         (aave_utilization_monitor cache)
        Gate 2:  pool_pre_fire        (dex_liquidity_worker cache)
        Gate 3:  onchain_hf_safety    (onchain_hf_cache)
        Gate 4:  size_filter          (debt USD bounds)
        Gate 5:  profit/dust          (pre_profit vs gas)
        Gate 6:  stale_precompute     (inline precompute fallback)
        Gate 7:  no_precompute        (inline precompute recovery)
        Gate 8:  drift_guard          (debt price drift)
        Gate 9:  stale_block          (liq_price freshness)
        Gate 10: oracle_not_ready     (oracle pending check)
        Gate 11: corr_ratio           (wstETH/weETH ratio gate)
        Gate 12: oracle_gate          (oracle vs liq_price)
        Gate 12b:oracle_unconfirmed   (_last_http_confirmed_price)
        Gate 13: pred_twin            (debt-side drift)
        Gate 16: ws_lead              (inclusion race guard)
        → try_claim(borrower)
        → allocate_nonce()
        → await _fire_async(raw_tx, ...)   [sniper_broadcast]

sniper_broadcast.py
  └── async _fire_async(raw_tx, borrower, ...)
        asyncio.gather(
          _send_http(arb1_sequencer),    # 2ms RTT
          _send_http(arb1_cdn),
          _send_http(publicnode),
          _send_wss(alchemy_wss),
          _send_kairos(gattaca_el),      # если profit ≥ $3
        )
        → receipt_collector (hot/cold split, остаётся thread)
```

---

## sniper_state.py — shared state

Единственный модуль без логики. Хранит состояние, которое читают все hot-path модули.
Инициализируется из `sniper_loop.py` при старте.

```python
# Подписание транзакций
account: LocalAccount
_contract_addr: str
CHAIN_ID: int
GAS_LIMIT_LIQUIDATION: int

# Кэши (читаются async, пишутся threads/async)
_presign_cache       # presigned raw_tx per borrower
_availability_cache  # aave reserve liquidity
_onchain_hf_cache    # confirmed on-chain HF

# Execution state
_executing: set[str]   # borrowers с активным TX
_nonce_counter: int
_operator_pool: list   # multi-EOA operators

# Broadcast
_http_sessions: dict[str, aiohttp.ClientSession]  # pre-warmed
_wss_sender: AsyncWeb3
```

---

## Граница asyncio ↔ threads

| Объект | Кто пишет | Кто читает | Тип защиты |
|---|---|---|---|
| `watchlist_cache` | threads (breakdown) | asyncio | GIL-atomic dict read |
| `price_cache` | asyncio (price_feed_loop) | threads (breakdown) | GIL-atomic |
| `oracle_price_cache` | asyncio (oracle_logs_loop) | asyncio (gates) | в одном loop — safe |
| `presign_cache` | threads (breakdown) | asyncio (gates) | `asyncio.Lock` на write |
| `borrowers_queue` | threads | threads | `queue.Queue` (thread-safe) |
| `execution_state` | asyncio (_try_execute) | asyncio | в одном loop — safe |

**Правило:** если объект пишется из threads И читается из asyncio — нужен `asyncio.Lock`.
Если только внутри asyncio loop — локи не нужны (один тред).

---

## Фазы реализации

### Фаза 0 — Модульное разделение (без asyncio)  (~2–3 дня)

Сначала делаем Split не меняя логику — только переносим код по файлам.
Цель: убедиться что архитектура рабочая до начала async-переписи.

```
1. sniper_state.py    — вынести shared state из sniper_loop.py
2. sniper_broadcast.py — перенести _fire_async, broadcast, keepalive (sync версии)
3. sniper_gates.py    — перенести _try_execute + gate helpers (sync версии)
4. sniper_oracle.py   — перенести oracle poll functions (sync версии)
5. sniper_loop.py     — оставить только main loop + wiring
```

Проверка: `python3 -c "from workers.sniper_loop import sniper_loop; print('OK')`

### Фаза 1 — Async broadcast  (~1–2 дня)

Самый изолированный модуль, начинаем здесь.

```
sniper_broadcast.py:
  requests.Session → aiohttp.ClientSession (pre-warmed при старте)
  asyncio.gather(*sends) вместо ThreadPoolExecutor
  _broadcast_keepalive_loop() → asyncio task
```

### Фаза 2 — Async oracle detection  (~2–3 дня)

```
sniper_oracle.py:
  price_worker (thread + Event) → async price_feed_loop() с AsyncWeb3 WS
  oracle_tx_worker (thread + poll) → async oracle_logs_loop() с await get_logs()
  hf_worker (thread) → инлайн в price_feed_loop (убираем отдельный тред)
  _oracle_poll_and_fire() → async coroutine
  _oracle_poll_sentinel() → async coroutine
  sequencer_feed_worker (thread) → async sequencer_feed_loop() с asyncio.open_connection()
```

CDN soft-block guard: `toBlock = N - 2` — переносим точно из v2.

### Фаза 3 — Async gate chain + main loop  (~3–5 дней)

```
sniper_gates.py:
  _try_execute() → async def _try_execute()
  Все 16 гейтов — pure in-memory, trivially async (нет await внутри гейтов)
  Единственные await: borderline RPC check (gate 11 rare case)

sniper_loop.py:
  sniper_loop() → asyncio.run(hot_main())
  hot_main() запускает все корутины:
    asyncio.gather(
      price_feed_loop(),
      oracle_logs_loop(),
      sequencer_feed_loop(),
      _broadcast_keepalive_loop(),
    )
```

---

## Что переносим из v2 без изменений

| Фикс | Файл | Константа/код |
|---|---|---|
| CDN soft-block guard | `sniper_oracle.py` | `toBlock = curr - 2` |
| sentinel_persist | `sniper_oracle.py` | `_SENTINEL_PERSIST_MAX_ROUNDS = 3` |
| oracle_tx comparison gate | `sniper_oracle.py` | `_last_http_confirmed_price` |
| corr-pair oracle gate | `sniper_gates.py` | Gate 11 `_corr_ratio_hf()` |
| inclusion<0 block | `sniper_gates.py` | Gate 0 `record_not_liquidatable_revert` |
| oracle_lag cooldown 30s | `services/receipt_collector.py` | `_is_corr_lag → 30s` ✅ уже перенесено |
| DEEP_LIQ_OVERRIDE | `sniper_gates.py` | Gate 0 `try_deep_override()` |

---

## Метрики успеха

| Метрика | v2 (факт) | v3 (цель) |
|---|---|---|
| Gate chain latency | 222–409ms | < 2ms |
| send p50 | 343ms | ~15–20ms |
| GIL overhead / fire | ~330ms | ~0ms |
| Threads в hot path | 5+ | 0 |
| Строк в sniper_loop.py | 3506 | ~400 |
| Конкурент min_ahead | 250ms | мы впереди на ~80ms |

---

## Порядок деплоя

```
v2 — живёт на Ohio, LIVE, не трогаем
v3 — разрабатываем локально, деплоим рядом в PAPER_MODE
     → после подтверждения метрик переключаем на LIVE
     → v2 ещё 48h как fallback
```
