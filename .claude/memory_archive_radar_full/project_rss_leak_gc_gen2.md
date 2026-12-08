---
name: project-rss-leak-gc-gen2
description: Root cause of slow engine RSS growth (~21MB/h) — Python gen2 never collected — and the gc_daemon fix deployed 2026-06-14
metadata: 
  node_type: memory
  type: project
  originSessionId: f99bb22a-6678-4bb4-9f76-691644ac78c1
---

Движок v3 медленно тёк по RSS: ~21MB/ч, монотонно с рестарта (236MB→626MB за 18ч на c6i.large 4GB). Это вынуждало периодические рестарты.

**Корень — НЕ отдельный кэш.** Проверено: watchlist плоский (~3465), positions_queue capped 20k, все per-borrower кэши (hf_history maxlen=20, execution_state evict-wired, и т.д.) ограничены; `mallopt(M_ARENA_MAX=2)` стоит, `malloc_trim(0)` крутится каждые 300с. RSS — живые объекты, аллокатор отдать не может.

Настоящая причина: `workers/sniper_loop.py:706 gc.disable()` выключает автосборку **глобально** (ради латентности hot-path). А единственные ручные сборы — `sniper_loop.py:237 gc.collect(0)` и `main.py gc_daemon → gc.collect(1)`. **`gc.collect(2)` не вызывался нигде** → циклический мусор, доживший до gen2, не освобождался никогда → монотонный рост из всех воркеров сразу.

**Фикс (deployed 2026-06-14):** в `main.py _gc_daemon_fn` добавлен ПОЛНЫЙ `gc.collect(2)` раз в ~10 мин (`_FULL_EVERY=5` × 120с), в безопасном окне: пропуск если `is_oracle_pending` (уже было) ИЛИ `execution_state.is_any_executing()` (добавлено) — полный сбор на ~600MB heap = пауза десятки-сотни мс, нельзя в момент фаера. Лог `[GC] full collect(2): freed=N objs`.

Проверка эффекта: RSS должен выходить на плато за часы (виджет «Память» на экране Система дашборда; engine_rss_mb в system_metrics). Связано с [[project-cpu-throttle-root-cause]].

NB: `radar.service` имеет мёртвые env `MEMPROFILE/MEMPROFILE_INTERVAL/MEMPROFILE_TOP` — в v3 их никто не читает (наследие v2), tracemalloc-снапшоты НЕ пишутся.
