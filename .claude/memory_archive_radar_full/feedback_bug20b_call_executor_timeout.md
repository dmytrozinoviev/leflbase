---
name: feedback-bug20b-call-executor-timeout
description: "BUG-20B — web3.py HTTPProvider ретраит таймаут 3-4x (54-120s), обход через _call_executor + _call_with_timeout"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 4575e7ee-5b19-44f3-a114-f0f5fea72677
---

## BUG-20B: web3.py session retry → 54-120s hung sweep threads

**Обнаружен:** 2026-05-26 ~14:00 UTC. Релапс BUG-20 несмотря на deployed fix.

**Корневая причина:** `web3.py HTTPProvider` с `request_kwargs={"timeout": 18}` создаёт
`requests.Session` с `HTTPAdapter(max_retries=Retry(...))` по умолчанию (3-4 ретрая).
При таймауте ОДНОГО вызова `requests` ретраит автоматически → `4 × 18s = 72s` на один
`mc.functions.aggregate3(calls).call()`.

**Why:** BUG-20 (skip inner fallback when circuit OPEN) не помог, т.к. САМА primary fallback
call занимала 54-120s из-за ретраев. Внешний `concurrent.futures` guard на 25s срабатывал,
но thread продолжал жить ещё 50-90s → `prev sweep still running` → 72% stale watchlist.

**How to apply:** Любой web3.py HTTPProvider с `timeout=N` НЕ гарантирует максимум `N` секунд
на `.call()`. Нужно оборачивать каждый `aggregate3` вызов в `_call_with_timeout()`:

```python
_call_executor = concurrent.futures.ThreadPoolExecutor(max_workers=20, thread_name_prefix="atk_rpc_call")
_CALL_TIMEOUT_SEC = 12.0
_CALL_TIMEOUT_FALLBACK_SEC = 8.0  # primary(12) + fallback(8) = 20s < SWEEP_TIMEOUT(25s)

def _call_with_timeout(mc, calls, timeout=None):
    t = timeout or _CALL_TIMEOUT_SEC
    fut = _call_executor.submit(mc.functions.aggregate3(calls).call)
    try:
        return fut.result(timeout=t)
    except concurrent.futures.TimeoutError:
        raise RuntimeError(f"aggregate3 call timeout after {t:.0f}s")
```

`max_workers=20` чтобы stuck threads (OS-TCP-timeout ~120s) не блокировали новые calls.
Abandoned threads завершаются асинхронно — нет нужды ждать.

**Deployed:** pid 1407644, 2026-05-26 14:13:03 UTC. Верификация: primary 12s, fallback 8s, stale=0% за 2min.
