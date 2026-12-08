---
name: feedback-decision-worker-parallel
description: "decision_worker: ThreadPoolExecutor(max_workers=2) — параллельная обработка WETH и WBTC батчей. _process_hf_batch() извлечена из decision_worker. Shared state (attack_mode_active, sniper_alerted, scorer_history) на module-level с locks."
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

# decision_worker — parallel batch processing (2026-05-24)

## Проблема
`decision_worker()` обрабатывал батчи последовательно. При одновременном WETH + WBTC
событии второй батч ждал завершения первого (~1s при CAP-20 кандидатах).
Flash crash с 10+ активами одновременно → накопление очереди.

## Решение
Pub/sub constraint: `subscribe(HF_BATCH)` = одна очередь получает ВСЕ события.
Два subscriber'а = 100% дублирование работы, NOT parallelism.

**Правильный подход:** один subscriber → `ThreadPoolExecutor(max_workers=2)` → каждый event
диспатчится в пул. WETH и WBTC батчи обрабатываются одновременно на 2 воркерах.

## Изменения

### Module-level shared state (после `_attack_count_lock`)
```python
_attack_mode_active: set[str] = set()
_attack_mode_lock = threading.Lock()
_sniper_alerted: dict[str, float] = {}
_sniper_alerted_lock = threading.Lock()
_scorer_history: dict = {"n_samples": 0, "avg_ttc_sec": None, "revert_rate": None}
_scorer_history_lock = threading.Lock()
_history_counter: int = 0
```

### _process_hf_batch(event: dict) → None
Извлечена вся логика обработки батча из `decision_worker()`. Ключевые детали:
- `global _attack_count, _history_counter` — для `+=` операций
- `_scorer_history_lock` — для чтения/записи scorer history + counter
- `_local_history = dict(_scorer_history)` — локальная копия для батча (снапшот под lock)
- `_attack_mode_lock` вокруг `.add()`, `.discard()`, `in` check — для корректного [ATTACK] log dedup
- `_sniper_alerted_lock` вокруг get/set паттерна
- `_sniper_alerted` prune: `_to_keep = {...}; _sniper_alerted.clear(); _sniper_alerted.update(_to_keep)` — без `global` (in-place)
- `_newly_added` pattern для `_attack_mode_active`: lock только вокруг add/check, print снаружи lock

### decision_worker() — thin dispatcher
```python
def decision_worker():
    from concurrent.futures import ThreadPoolExecutor
    queue = subscribe(HF_BATCH)
    _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="decision")
    while True:
        event = queue.get()
        _health.heartbeat("decision_worker")
        _pool.submit(_process_hf_batch, event)
```

## Deployed
pid 1253552 (2026-05-24 19:49)

## How to apply
- Если нужно увеличить параллелизм — только менять `max_workers` в ThreadPoolExecutor
- Pub/sub constraint неизменен: НИКОГДА не запускать два `decision_worker()` потока — каждый получит ВСЕ события
- `_process_hf_batch` — module-level функция, не nested (иначе GIL + closure issues)
- Per-batch state (`_batch_opps`, `_batch_start`) — обязательно локальный в `_process_hf_batch`
- Shared state добавлять только если нужен межбатчевый dedup (логи, cooldown); для latency-критичного кода — локальный
