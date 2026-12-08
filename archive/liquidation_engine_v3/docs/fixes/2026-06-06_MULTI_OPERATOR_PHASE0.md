# Multi-Operator Phase 0 Fire — 2026-06-06

## Суть

**Проблема:** Phase 0 (PRE_EVENT_FIRE) проигрывал Kairos ordering в ~93% случаев.

Kairos Express Lane даёт ordering preference внутри блока, но конкуренты подают свои TXs одновременно через тот же механизм. При 1 TX от нас vs N TX от конкурентов — мы выигрываем в 1/(N+1) случаев.

**Решение:** Вместо одного TX на Phase 0 — 5 TX одновременно (primary + KEY1..KEY4).
Каждый оператор — независимый EOA с независимым nonce. 5 TX летят в Kairos одновременно.
Только один может успешно ликвидировать, остальные 4 ревертнут с `not_liquidatable` — но revert через Kairos бесплатный (pay-per-success).

**Ожидаемый эффект:** win rate ~7% → ~35-60% (в зависимости от числа конкурентов).

---

## Архитектура изменений

```
decision_worker._try_presign()
  ├── primary (execution_state nonce)   → presign_cache[""] 
  ├── KEY1 (op_pool nonce)              → presign_cache["0x8cB24baB..."]
  ├── KEY2 (op_pool nonce)              → presign_cache["0xc37a76BE..."]
  ├── KEY3 (op_pool nonce)              → presign_cache["0x32541968..."]
  └── KEY4 (op_pool nonce)              → presign_cache["0xE51Fc68A..."]

sniper_gates._try_execute_aio() [Phase 0]
  ├── get_all_presigned() → 4 extra TXs
  ├── fire_presigned_multi_aio()        → Kairos ×4
  └── _fire_async_coro()                → Kairos ×1 (primary, полные forensics)
```

---

## Изменения по коду

### `cache/presigned_tx_cache.py` — полная перестройка структуры

**Было:**
```python
_cache: dict[str, list[PreSignedEntry]]   # borrower → [entries]
store(borrower, entries)
get(borrower, nonce, gas_wei)
```

**Стало:**
```python
_cache: dict[str, dict[str, list[PreSignedEntry]]]  # borrower → {op_addr → [entries]}
store(borrower, entries, operator_addr="")           # op_addr="" = primary
get(borrower, nonce, gas_wei, operator_addr="")
get_all_presigned(borrower, gas_wei) → list[tuple[str, int, bytes]]  # новый метод
```

`PreSignedEntry` получил поле `operator_addr: str = ""`.

Обратная совместимость: primary оператор хранится под ключом `""` — все существующие вызовы без `operator_addr` работают без изменений.

`stats()` теперь возвращает также `cached_operator_slots` (сумма слотов по всем операторам).

---

### `services/wallet.py` — новая функция

```python
def get_all_accounts() -> list[LocalAccount]:
    """Return primary account followed by all valid OPERATOR_KEYS accounts."""
```

Lazy-init, cached в `_all_accounts`. Возвращает primary + все валидные ключи из `config.OPERATOR_KEYS`.

---

### `cache/operator_pool.py` — новая функция

```python
def advance_nonce_by_address(address: str, to_at_least: int) -> None:
    """Advance nonce by address if to_at_least > current (multi-op fire path)."""
```

Используется в `fire_presigned_multi_aio()` для инкремента nonce после отправки TX.

---

### `workers/decision_worker.py` — `_try_presign()` подписывает все 5 операторов

**Было:** подписывал только primary (`_presign_account`).

**Стало:**
- Lazy-init `_presign_all_accounts` через `wallet.get_all_accounts()`
- Цикл `for acct in _presign_all_accounts`:
  - Primary: nonce из `execution_state` (`_get_nonce_hint()`)
  - Extras: nonce из `op_pool.get_nonce_for_address(acct.address)` (read-only, не аллоцирует)
  - Пропускает extra если `op_pool` не знает оператора (ещё не зарегистрирован)
  - Сохраняет в `presign_cache` с `operator_addr=""` для primary, `operator_addr=acct.address` для extras
  - Skip если уже есть свежая presign для этого оператора

Стоимость: ~4ms ECDSA × 4 extra ops = ~16ms в decision_worker background — не блокирует hot path.

---

### `workers/sniper_broadcast.py` — новая функция `fire_presigned_multi_aio()`

```python
def fire_presigned_multi_aio(
    extra_presigned: list[tuple[str, int, bytes]],  # (op_addr, nonce, raw_tx)
    borrower: str, profit: float, coll_symbol: str,
) -> None:
```

Для каждого extra оператора:
1. `asyncio.run_coroutine_threadsafe(_do_broadcast_aio(raw_tx, include_gattaca=True), _aio_loop)`
2. Лог: `[KAIROS_MULTI] op=0x... nonce=N borrower=... profit=$...`
3. `op_pool.advance_nonce_by_address(op_addr, nonce + 1)` — чтобы execution_worker не переиспользовал nonce

Нет forensics, нет DB write — только fire. Только один TX может подтвердиться на-чейне.

---

### `workers/sniper_gates.py` — инъекция в Phase 0 path

Добавлен блок перед `await _fire_async_coro(...)`:

```python
if _pre_event_fire:
    _all_presigned = _presign_cache.get_all_presigned(borrower, gas_price_wei)
    _extra_presigned = [
        (a, n, r) for a, n, r in _all_presigned
        if a  # skip primary (operator_addr="" is primary, already covered)
    ]
    if _extra_presigned:
        from workers.sniper_broadcast import fire_presigned_multi_aio as _fire_multi
        _fire_multi(_extra_presigned, borrower, pos.pre_profit, coll_symbol)
```

Весь блок в `try/except` — ошибка multi-op никогда не блокирует primary fire.

---

## Логи

**При Phase 0 multi-fire (4 extra operators):**
```
[KAIROS_MULTI] op=0x8cB24baB nonce=625 borrower=0x1234... profit=$102.35 [wstETH]
[KAIROS_MULTI] op=0xc37a76BE nonce=30 borrower=0x1234... profit=$102.35 [wstETH]
[KAIROS_MULTI] op=0x32541968 nonce=12 borrower=0x1234... profit=$102.35 [wstETH]
[KAIROS_MULTI] op=0xE51Fc68A nonce=6 borrower=0x1234... profit=$102.35 [wstETH]
[KAIROS_EL] queued profit=$102.35 borrower=0x1234...        ← primary
[SNIPER] FIRE 0x1234... HF=0.9980 profit=$102.35 ... [PRE_EVENT_AIO]
```

---

## Граничные случаи

| Случай | Поведение |
|--------|-----------|
| Оператор не зарегистрирован в op_pool | `_try_presign()` пропускает его |
| Presign газ устарел (>10% drift) | `get_all_presigned()` не возвращает его |
| Presign TTL истёк (>25s) | `get_all_presigned()` не возвращает его |
| Phase 0 не triggered | Блок не выполняется, нет лишних fires |
| Ошибка multi-op fire | `try/except` — primary fire продолжается |
| Nonce конфликт после fire | `advance_nonce_by_address()` + обычный receipt_collector resync |
