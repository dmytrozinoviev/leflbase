# Session 2026-06-05 — Баги, фиксы, успешные ликвидации

## Контекст

После последнего рестарта бот перестал стрелять совсем. Сессия начата в разгар cascade (WBTC/WETH пролив).
В ходе сессии найдены и задеплоены 4 критических фикса. Суммарно в сессии сделаны 3 подтверждённые ликвидации.

---

## Успешные ликвидации

### Блок 470336990 — 3×WETH/USDC.e (14:21:15)

| borrower | пара | profit | gas | send | inclusion | rpc |
|---|---|---|---|---|---|---|
| `0x36fbbb20` | WETH/USDC.e | $0.08 | 756,358 | 196ms | −371ms | arb1-sequencer |
| `0x152AC4a8` | WETH/USDC.e | $0.08 | 756,486 | 238ms | −356ms | arb1-sequencer |
| `0x26903CE9` | WETH/USDC.e | $0.08 | 796,623 | 278ms | −345ms | arb1-sequencer |

**Почему взяли:**
- Позиции были глубоко в watchlist при HF = 0.9865–0.9927 (oracle уже подтвердил ликвидируемость)
- Profit < $3 → Gattaca EL не активировался → прямой arb1-sequencer
- Oracle к моменту TX уже был обновлён → inclusion < 0 означает только задержку receipt_collector (не oracle race)
- Оба бага (no_nonce + gas_cache) к этому моменту были уже исправлены

**Почему profit мал:** позиции с debt ≈ $1, максимально допустимая доля — 50% (close_factor). Газ ≈ $0.05, чистый профит ≈ $0.03 каждая.

---

## Пропущенные ликвидации (конкуренты)

| borrower | пара | profit | конкурент | gas конкурента | причина |
|---|---|---|---|---|---|
| `0x68B7232E` | WBTC/USDC | $167 | `0x17a44ff6...` | 0.031 gwei | oracle race + NOT_LIQ_BLOCK 60s |
| `0xCA271CAd` | WBTC/USDC | $12 | `0x17a44ff6...` | 0.031 gwei | watchlist_missed |
| `0x4A958996` | WBTC/USDC | $1,379 | — | — | oracle race revert + NOT_LIQ_BLOCK |
| `0x03d60763` | WETH/USDC | $3,068 | — | — | oracle race + NOT_LIQ_BLOCK, потом HF восстановился |
| `0xb9bfbBD7` | WBTC/USDC | $860 | — | — | oracle race + HF восстановился |
| weETH/WETH ×N | weETH/WETH | $32,042 ×N | неизвестен | — | не в watchlist или partial_liq конкурента |

---

## Найденные баги и фиксы

---

### BUG-1: no_nonce — нонс никогда не инициализировался [КРИТИЧЕСКИЙ]

**Симптом:** `skips/60s: no_nonce=22/min` — все fire attempts молча падали  
**Лог:** `[SNIPER] skip no_nonce borrower=0x...`  
**Обнаружен:** 2026-06-05, сессия началась, скипы 22/мин

**Корень:**  
В v2 `set_nonce_hint()` вызывался из `execution_worker`. В v3 `execution_worker` DORMANT (`FAST_LANE_ENABLED=False`). В итоге:
- `_nonce_hint = -1` с момента старта процесса
- `allocate_nonce(1)` возвращает -1 при `_nonce_hint < 0`
- Gate в `sniper_gates.py:1125` проверяет `if nonce < 0: _skip("no_nonce")`
- `operator_pool.register()` тоже никогда не вызывался → операторы не зарегистрированы

**Фикс** (`workers/sniper_loop.py`, `hot_main()`):
```python
# После get_account():
_w3_nonce = Web3(Web3.HTTPProvider(config.RPC_WARM, request_kwargs={"timeout": 5.0}))
_chain_nonce = _w3_nonce.eth.get_transaction_count(account.address, "pending")
set_nonce_hint(_chain_nonce)
print(f"[HOT_MAIN] primary nonce bootstrapped: {_chain_nonce} ({account.address[:10]}…)")
for _op_acc in _OPERATOR_ACCOUNTS:
    _op_nonce = _w3_nonce.eth.get_transaction_count(_op_acc.address, "pending")
    _op_pool.register(_op_acc, _op_nonce)
```

**Подтверждение:** после деплоя `[HOT_MAIN] primary nonce bootstrapped: 2817`, все 4 оператора зарегистрированы, `no_nonce` исчез из skip stats.

---

### BUG-2: gas_cache.py — дублированное no-op определение [КРИТИЧЕСКИЙ]

**Симптом:** все TX отклонялись sequencer с `maxFeePerGas: 20400000 < baseFee: 22120000`. Газ замёрз на 0.020 gwei навсегда.  
**Обнаружен:** 2026-06-05, после фикса BUG-1 выстрелы пошли но receipt_collector давал 5s timeout вместо подтверждений

**Корень:**  
В `cache/gas_cache.py` было ДВА определения `update_gas_price`:
```python
def update_gas_price(price_gwei: float) -> None:
    global _gas_price_gwei
    if price_gwei and price_gwei > 0:
        with _lock:
            _gas_price_gwei = price_gwei

def update_gas_price(price_gwei: float) -> None:
    pass  # ← второе переопределяло первое
```
Python использует последнее определение → все вызовы `update_gas_price()` были no-op. Газ застрял на дефолте 0.020 gwei. Базовая комиссия блока = 0.022–0.025 gwei → все TX отклонялись.

**Дополнительно:** `update_gas_price` нигде не вызывался из кодовой базы (кроме тестов). Не было ни bootstrap-вызова, ни периодического обновления.

**Фикс** (`cache/gas_cache.py`):
```python
# Удалено дублированное no-op определение
def update_gas_price(price_gwei: float) -> None:
    global _gas_price_gwei
    if price_gwei and price_gwei > 0:
        with _lock:
            _gas_price_gwei = price_gwei
```

**Фикс** (`workers/sniper_loop.py`, `hot_main()`):
```python
# Bootstrap при старте:
_chain_gas_wei = _w3_nonce.eth.gas_price
_upd_gas(_chain_gas_wei / 1e9)

# Периодическое обновление каждые 15s в _maintenance_loop:
_gp_wei = await asyncio.to_thread(_w3_kairos.eth.gas_price)
_upd_gas(_gp_wei / 1e9)
```

**Подтверждение:** `[HOT_MAIN] gas price bootstrapped: 0.0227 gwei`, TX пошли.

---

### BUG-3: gas bootstrap использовал eth.gas_price вместо baseFeePerGas [P1]

**Симптом:** после рестарта первые TX отклонялись `max fee per gas less than block base fee`  
**Лог:** `[partial_fail: arb1-sequencer.arbitrum.io:RPC error: max fee per gas less than block base fee]`  
**Обнаружен:** 2026-06-05, сессия — первый fire после restart процесса 308834

**Корень:**  
`eth.gas_price` возвращал legacy gas price (0.0205 gwei) который иногда ниже актуального `baseFeePerGas` блока (0.021–0.025 gwei во время cascade). Результат: первый fire сразу после рестарта использовал слишком низкий газ.

**Фикс** (`workers/sniper_loop.py`):
```python
# Bootstrap (hot_main):
_latest_blk = _w3_nonce.eth.get_block('latest')
_base_fee_wei = getattr(_latest_blk, 'baseFeePerGas', 0) or _w3_nonce.eth.gas_price
_chain_gas_wei = max(int(_base_fee_wei * 1.15), int(config.ARBITRUM_MIN_GAS_PRICE_WEI * 1.1))
_upd_gas(_chain_gas_wei / 1e9)
print(f"[HOT_MAIN] gas price bootstrapped: {_chain_gas_gwei:.4f} gwei (baseFee={_base_fee_wei/1e9:.4f})")

# Периодическое обновление (_maintenance_loop, каждые 15s):
_blk = await asyncio.to_thread(_w3_kairos.eth.get_block, 'latest')
_bf_wei = getattr(_blk, 'baseFeePerGas', 0) or ...
_gp_wei = max(int(_bf_wei * 1.15), int(config.ARBITRUM_MIN_GAS_PRICE_WEI * 1.1))
```

**Подтверждение:** `gas price bootstrapped: 0.0234 gwei (baseFee=0.0203)` — буфер 15% над baseFee.

---

### BUG-4: oracle_confirmed fires блокировались inclusion<0 lock'ом [КРИТИЧЕСКИЙ]

**Симптом:** позиции с `NOT_LIQ_BLOCK category="incl"` не могли стрелять 60 секунд ни по какому пути. За эти 60s конкуренты забирали ликвидации.  
**Обнаружен:** 2026-06-05 — `0x68B7232E` ($167), `0x4A958996` ($1,379), `0x03d60763` ($3,068) все заблокированы, конкурент взял `0x68B7232E`

**Корень:**  
Pre-event fire (Path A, `PRE_EVENT_FIRE_FAST_LANE=True`) стреляет через Gattaca EL когда `is_oracle_pending=True`. Но наш TX попадает в блок за 200–700ms ДО oracle update TX → `not_liquidatable` revert с `inclusion < 0`. Механизм:
1. 2× revert с `inclusion < 0` в окне 90s → `NOT_LIQ_BLOCK 60s`, `_block_category = "incl"`
2. `category="incl"` — НЕ deep-overridable (`try_deep_override` возвращает False для "incl")
3. Gate 0 (`is_contract_revert_blocked`) применяется ко ВСЕМ путям включая Phase 2 (oracle-confirmed)
4. Phase 2 fires (`oracle_confirmed=True`) тоже блокируются на 60s — хотя они физически не могут иметь inclusion<0 (oracle уже в цепи)

**Причина oracle race:** Arbitrum sequencer создаёт батчи каждые ~250ms. Наш TX попадает в батч на T=50–200ms. Oracle TX попадает в батч на T=631ms. Gattaca EL не может поставить наш TX ПОСЛЕ oracle TX потому что они в разных батчах (наш уже зафиналайзен раньше).

**Фикс** (`cache/execution_state.py`):
```python
def is_incl_blocked(borrower: str) -> bool:
    """True если текущий блок borrower'а = inclusion<0 oracle-race блок."""
    with _contract_revert_lock:
        until = _contract_revert_blocked_until.get(borrower, 0.0)
        if until == 0.0 or time.time() >= until:
            return False
        return _block_category.get(borrower, "") == "incl"
```

**Фикс** (`workers/sniper_gates.py`, Gate 0):
```python
if is_contract_revert_blocked(borrower):
    # Oracle-confirmed fires bypass inclusion<0 blocks: oracle is already on-chain,
    # TX cannot land before oracle → inclusion<0 impossible → block irrelevant.
    if oracle_confirmed and is_incl_blocked(borrower):
        pass  # bypass — oracle confirmed, incl block does not apply
    else:
        # ... existing deep override + skip logic ...
        return False
```

**Логика:** если `oracle_confirmed=True` (Phase 2, sniper_oracle.py вызвал после receipt oracle TX), oracle уже в блоке → наш TX не может попасть ДО oracle → inclusion<0 невозможно физически → "incl" блок неприменим.

**Файлы:** `cache/execution_state.py`, `workers/sniper_gates.py`

---

### BUG-5: corr пары (WETH/wstETH) стреляли до подтверждения oracle [P1]

**Симптом:** `trigger=oracle_lag liq_age=29s inclusion=-672ms cause=not_liquidatable cooldown=30s`  
**Лог:** `[SNIPER] REVERT 0x6e941991... WETH/wstETH gas=318429 reverts=1`  
**Обнаружен:** 2026-06-05, единичный реверт после успокоения рынка

**Корень:**  
`_corr_ratio_hf()` использует `get_oracle_price()` → `oracle_price_cache`. Этот кэш обновляется WS событиями Chainlink, которые опережают on-chain подтверждение на 100–250ms. Для corr пары WETH/wstETH:
- `_ratio_hf = (oracle_WETH / oracle_wstETH) / corr_ratio_liq`
- WS показывает ratio < 1.0 (ликвидируема) — Aave ещё не обновился
- `_get_onchain_ratio("WETH")` возвращает `None` (WETH не LST, не в `_onchain_ratios`) → резервная проверка не срабатывает
- TX стреляет за 672ms до on-chain oracle update → `not_liquidatable`

**Фикс** (`workers/sniper_gates.py`):
```python
# В блоке `else` (ratio_hf < 1.0 прошёл), перед остальными проверками:
if not oracle_confirmed:
    _http_c = get_last_http_confirmed_oracle_price(coll_symbol)
    _http_d = get_last_http_confirmed_oracle_price(debt_symbol)
    _crl_chk = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
    if _http_c > 0 and _http_d > 0 and _crl_chk > 0:
        if (_http_c / _http_d) / _crl_chk >= HF_EXECUTION_THRESHOLD:
            _skip("corr_http_not_confirmed")
            _add_sniper_target(borrower, ttl=15)
            return False
```

**Логика:** `get_last_http_confirmed_oracle_price` — цена, подтверждённая через HTTP-поллинг, т.е. то что Aave уже видит. Если HTTP-confirmed ratio ещё ≥ threshold → oracle не обновился → ждём. Когда oracle подтверждается → `oracle_confirmed=True` (Phase 2) обходит эту проверку и стреляет успешно.

---

## Почему 3 успеха сработали, а потом пошли реверты

### Три условия у успешных позиций

**1. Oracle уже был подтверждён ДО выстрела**

Позиции `0x36fbbb20`, `0x152AC4a8`, `0x26903CE9` имели HF=0.9865–0.9927 — они находились в watchlist с HF<1.0 уже некоторое время. Chainlink oracle обновился и подтвердил их ликвидируемость заранее. Когда мы выстрелили — Aave уже читал новую цену.

`inclusion=-371ms` в SUCCESS логе означает **не** "мы опередили oracle". Это значит receipt_collector получил oracle event с задержкой 371ms после того как блок уже был смайнен. TX был валиден на момент майнинга. Oracle подтвердил позицию ещё раньше.

**2. Profit < $3 → arb1-sequencer, не Gattaca**

`GATTACA_MIN_PROFIT_USD = 3.0`. Profit=$0.08 — ниже порога. Бот отправил TX напрямую через `arb1-sequencer`, минуя Gattaca EL и весь pre-event flow. Нет попытки обогнать oracle — просто прямой выстрел по подтверждённой позиции.

**3. `is_oracle_pending=False` в момент выстрела**

Oracle не находился "в полёте" для этих позиций. Gate не пошёл по Path A (pre-event), не пробовал обогнать oracle TX.

### Почему не продолжились по тому же пути

После $0.08 successes появились крупные WBTC позиции ($197, $1378, $3068). Вот что изменилось:

**1. Profit > $3 → Kairos/Gattaca EL обязателен**

Бот видит $197 профита — выше порога Gattaca. Маршрут автоматически переключился на `gattaca_el` + pre-event path.

**2. Позиции только что пересекли порог (HF≈1.001 по CEX)**

В отличие от $0.08 позиций которые давно ниже 1.0, WBTC позиции только сейчас опускались ниже по CEX цене. Oracle Chainlink ЕЩЁ не обновился (лагает 200–700ms за CEX).

**3. `is_oracle_pending=True` → Path A (pre-event fire)**

Sequencer feed показал oracle TX в pipeline. Логика: "стреляем сейчас через Gattaca, Kairos поставит наш TX сразу после oracle TX в том же блоке." Теория правильная, практика — нет.

**4. Почему Gattaca не помог с ordering**

Arbitrum создаёт батчи каждые ~250ms. Наш TX попадал в батч на T=50–200ms. Oracle TX попадал в батч на T=631ms. Это **разные батчи** — Gattaca EL даёт приоритет внутри батча, но не может переставить TX из раннего батча в поздний. Результат: inclusion=-400...-700ms, `not_liquidatable` revert каждый раз.

**5. NOT_LIQ_BLOCK 60s заблокировал Phase 2 (BUG-4)**

После 2 inclusion<0 реверта → блок 60s с category="incl". Главная проблема: Phase 2 (`oracle_confirmed=True`, стреляет ПОСЛЕ oracle receipt) тоже блокировалась тем же Gate 0. Когда oracle подтвердился через 631ms — Phase 2 хотела выстрелить, но видела блок → пропускала → конкурент забирал позицию.

### Схема

```
$0.08 позиции (HF=0.987)          $197+ позиции (HF=1.001 по CEX)
│                                  │
Profit < $3                        Profit > $3
→ arb1-sequencer                   → gattaca_el + pre-event
│                                  │
Oracle уже обновлён                Oracle NOT YET updated
is_oracle_pending=False            is_oracle_pending=True
│                                  │
✅ SUCCESS                         ❌ REVERT inclusion<0
                                   → NOT_LIQ_BLOCK 60s (category=incl)
                                   → Phase 2 тоже заблокирована (BUG-4)
                                   → конкурент забирает
```

### Что теперь (после фиксов BUG-4 + BUG-5)

Цепочка для крупных позиций:
1. Pre-event (Gattaca) → revert 1–2 раза → NOT_LIQ_BLOCK 60s
2. Oracle подтверждается через ~631ms
3. Phase 2 (`oracle_confirmed=True`) **обходит** incl-блок (BUG-4 fix) → выстрел
4. HTTP-confirmed check пройден (BUG-5 fix) → oracle точно в цепи → SUCCESS

---

## Архитектурный вывод: Path A vs Path B

| | Path A (Pre-event) | Path B (Oracle-confirmed) |
|---|---|---|
| Trigger | `is_oracle_pending=True` | oracle TX receipt confirmed |
| Timing | T=0ms, oracle TX в feed | T~631ms после oracle |
| RPC | gattaca_el | arb1-sequencer / gattaca_el |
| Блок | N (тот же что oracle) | N+1 или конец N |
| inclusion | −200 до −700ms (TX раньше oracle) | 0 или positive |
| Revert риск | ВЫСОКИЙ — oracle race | НЕТ |
| Защита | NOT_LIQ_BLOCK 60s после 2 revert | — |
| Наши успехи | 0 из ~15 попыток | 3 из 3 |

**Вывод:** Path A через Gattaca EL не работает потому что мы не можем гарантировать ordering в пределах блока — оба TX попадают в разные батчи (наш раньше). Phase 2 (oracle-confirmed) работает надёжно.

**Конфиг:**
```python
PRE_EVENT_FIRE_FAST_LANE = True   # оставить — иногда может работать при глубоком движении
PRE_EVENT_FIRE_DEPTH_GUARD = 0.999
```

---

## Хронология сессии

| время | событие |
|---|---|
| ~14:10 | Обнаружено: no_nonce=22/min, нет ни одного FIRE |
| 14:12 | BUG-1 (no_nonce) задеплоен — первые FIRE пошли |
| 14:12–14:13 | 3 попытки ($105, $197, $6): FIRE → REVERT `not_liquidatable` inclusion<0 |
| 14:13 | BUG-2 (gas_cache no-op) обнаружен — TX не подтверждались (5s timeout, нонс не рос) |
| ~14:15 | BUG-2 задеплоен: газ 0.0227 gwei |
| 14:21:15 | **3 SUCCESS: 0x36fbbb20, 0x152AC4a8, 0x26903CE9 (WETH/USDC.e, $0.08 ×3)** |
| 14:25–14:30 | Cascade WBTC/WETH: все Gattaca fires ревертят с inclusion<0 |
| 14:26–14:30 | NOT_LIQ_BLOCK накапливается (10 позиций заблокированы) |
| 14:30 | `0x68B7232E` ($167) взят конкурентом пока в 60s блоке |
| 14:35 | `0x4A958996` ($1,379), `0x03d60763` ($3,068) блокированы, цены восстановились |
| 14:39 | BUG-3 (gas bootstrap) обнаружен, BUG-4 (oracle_confirmed bypass) обнаружен и задеплоен |
| 14:41 | BUG-3 задеплоен — `baseFeePerGas×1.15` bootstrap |
| 14:41 | Бот работает: nonce=2837, 4 оператора, газ 0.0234 gwei |
