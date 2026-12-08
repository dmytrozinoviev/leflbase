---
name: feedback-dual-sequencer-feed
description: "DUAL-FEED: два независимых WSS к arb1.arbitrum.io/feed — FEED-A + FEED-B. Dedup через _update_oracle_price() → False если цена неизменна → notify_update гейтирован на _changed."
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

# DUAL-FEED — двойной sequencer feed WSS (2026-05-24)

## Проблема
`wss://arb1.arbitrum.io/feed` рвёт соединение каждые 22-90s (server-side rotation).
Один reconnect = blind window 1-3s → пропускаем early signal для 2-5% oracle events.

## Решение
Два независимых WSS соединения: FEED-A (primary) + FEED-B (backup).

### Файлы изменены
- `services/sequencer_feed.py`:
  - `_run_feed(conn_id: str = "A")` — добавлен параметр, логи с `[FEED-{conn_id}]`
  - `sequencer_feed_worker(conn_id: str = "A")` — добавлен параметр, передаёт в `_run_feed(conn_id)`
- `main.py`: два воркера вместо одного:
  ```python
  ("sequencer_feed",   sequencer_feed_worker, ("A",)),
  ("sequencer_feed_b", sequencer_feed_worker, ("B",)),
  ```

### Dedup
`_update_oracle_price()` возвращает `False` если цена не изменилась.
В calldata path:
```python
_changed = _update_oracle_price(_eff_sym, _new_price)
...
_notify_oracle_event(_eff_sym)  # always — Phase 1 deduplicates internally
if _changed:
    notify_update(_eff_sym)  # только если цена новая
```
Второй коннект получает тот же TX ~10ms позже → `_update_oracle_price` returns False → `notify_update` не вызывается.

### Direct aggregator path
`notify_update` вызывается unconditionally в прямом aggregator path (addr_lc in agg).
Это pre-event signal (без декодированной цены) — дублирующий wake ~10ms harmless,
sniper проверяет реальные условия оба раза.

## Результат (pid 1250575)
```
[FEED-A] connected — 19:09:41
[FEED-B] connected — 19:09:57
[FEED-A] disconnected (ping/pong timed out) — 19:11:13  ← B жив
[FEED-B] disconnected — 19:12:44
[FEED-A] connected — 19:12:44  ← A вернулся к моменту B disconnect
[FEED-B] connected — 19:12:44
```
Blind window: ~0% (один из двух всегда жив при non-simultaneous rotation).

## How to apply
- При добавлении нового worker для sequencer_feed — всегда передавать conn_id как аргумент.
- `_process_message` — module-level функция, conn_id не нужен (dedup через price equality).
- Если оба A и B ротируются одновременно (rare) — 1-3s gap возможен. Alchemy WS fallback покрывает.
