---
name: feedback-bug12-attack-refresh-60s-hang
description: BUG 12 — attack_refresh 60s hang due to Alchemy keep-alive TCP stuck; hard timeout fix via concurrent.futures
metadata: 
  node_type: memory
  type: feedback
  originSessionId: c7955ed6-1a1a-462b-a6fd-e98dc12227c2
---

attack_refresh `_run_sweep()` может зависать на 60s+ даже при `request_kwargs={"timeout": 18}`.

**Why:** `HTTPProvider` timeout=18s срабатывает для новых TCP соединений (connect timeout). Для **keep-alive** соединений, если Alchemy перестаёт слать данные (не закрывает сокет), `requests` не прерывает read до OS TCP keepalive (~60-90s). BUG 10 fix (8→18s) этот кейс не закрывал.

Наблюдалось: `cycle #59 | 60238ms` при одновременной деградации обоих RPC.

**Fix (задеплоен 2026-05-25 20:52, pid 1344723):**
- Обернуть `_run_sweep()` в `concurrent.futures.ThreadPoolExecutor.submit().result(timeout=25s)`
- `concurrent.futures` timeout — OS-level, срабатывает независимо от TCP state
- На timeout: `_reset_alchemy_connection()` → следующий цикл создаёт fresh TCP
- `_sweep_executor = ThreadPoolExecutor(max_workers=2)` — позволяет следующему sweep стартовать если предыдущий ещё бежит

**How to apply:** При любых зависаниях `_run_sweep` — всегда обёртка через `concurrent.futures`, не `request_kwargs` timeout.
