# BUG-CORR-REVERSE: False Positive Fires для WETH/wstETH и weETH/WETH

**Дата обнаружения:** 2026-06-10 (пост-фикс мониторинг)  
**Дата документирования:** 2026-06-11  
**Severity:** P0 — гарантированные ревёрты, потери газа, 11 подтверждённых случаев  
**Файлы:** `workers/sniper_gates.py`, `workers/price_worker.py`

---

## Сводка

После деплоя PHASE1-фиксов (2026-06-09) все 11 оставшихся ревёртов — два отдельных класса ложных срабатываний для пар с WETH и LST (liquid staking tokens):

| Пара | Файры | On-chain HF | Механизм |
|------|-------|-------------|---------|
| WETH/wstETH | 7 | 1.0041 (константно) | Отсутствует on-chain ratio guard для WETH-коллатерала |
| weETH/WETH | 4 | 1.0020 (константно) | Inflated `corr_ratio_liq` из-за stale `liq_price` при тике WETH |

**On-chain верификация:** скрипт `analytics/forensics_0605/revert_forensics_0610.py` вызвал `getUserAccountData` на блоках B-1, B, B+1 для всех 11 ревёртов. HF ни разу не опускался ниже 1.0.

---

## Баг 1 (BUG-REVERSE-WSTETH): WETH/wstETH — нет on-chain guard для WETH-коллатерала

### Контекст

Пара WETH/wstETH — «обратная» (reverse) корреляционная пара. Позиция ликвидируема когда wstETH дорожает относительно WETH (стейкинг yield накапливается). В `CORRELATED_DEBT_SIDE` (debt_side_utils.py:23) эта пара присутствует с 2026-05-27.

### Механизм ложного срабатывания

В `sniper_gates.py` на строках 1154–1159 — on-chain ratio guard, защищающий от false positive:

```python
_on_r = _get_onchain_ratio(coll_symbol)          # coll_symbol = "WETH"
_crl_v = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
if (_on_r and _on_r[0] > 0 and _crl_v > 0 and _on_r[0] / _crl_v >= 1.0):
    _skip("corr_onchain_not_liq")
    return False
```

`_get_onchain_ratio("WETH")` всегда возвращает **None**. Это жёстко закодировано: `_RATIO_CONTRACTS` в `price_worker.py:113-116` содержит только `"weETH"` (getRate()) и `"wstETH"` (stEthPerToken()). "WETH" там нет.

```python
_RATIO_CONTRACTS = {
    "weETH":  ("0x35751007...", "getRate",       1e18),
    "wstETH": ("0x5979D7b5...", "stEthPerToken", 1e18),
    # "WETH" — ОТСУТСТВУЕТ
}
```

→ `_on_r = None` → вся блокирующая проверка пропускается.

### Почему _ratio_hf ложно показывает < 1.0

`_corr_ratio_hf("WETH", "wstETH", pos, oracle=True)` вычисляет:
```python
return (oracle_price("WETH") / oracle_price("wstETH")) / corr_ratio_liq
```

Aave использует `stEthPerToken()` непосредственно из контракта wstETH для расчёта HF. Наш `oracle_price("wstETH")` берётся из Chainlink feed, который:
- обновляется раз в час (heartbeat) или при >0.5% отклонении
- может быть на несколько минут позади `stEthPerToken()` в момент накопления yield

Когда `stEthPerToken` чуть выше Chainlink wstETH-цены: наш ratio (WETH/wstETH) оказывается чуть ниже реального, `_ratio_hf` < 1.0 → гейт 11 пропускает → TX → ревёрт (on-chain HF=1.0041).

### Доказательство

```
WETH/wstETH файры (7 штук):
  oracle_ratio ∈ [0.9968, 0.9991]  (наш ratio_hf: < 1.0)
  inclusion_ms ∈ [+47ms, +312ms]  (все AFTER oracle update)
  HF@block-1 = HF@block = HF@block+1 = 1.0041 (константно, ETH-инвариантно)

→ on-chain HF был 1.0041 в течение всего времени; ревёрт неизбежен
```

---

## Баг 2 (BUG-WETH-LIQPRICE-STALE): weETH/WETH — inflated corr_ratio_liq при тике WETH

### Контекст

Пара weETH/WETH — «прямая» (forward) корреляционная пара. Ликвидируема когда weETH дешевеет относительно WETH (depeg или slashing). On-chain ratio guard для `coll_symbol="weETH"` существует и использует `_get_onchain_ratio("weETH")` (getRate() из 0x35751007..., polling каждые 15с).

### Механизм ложного срабатывания

`_update_corr_ratio_liq_watchlist` в `price_worker.py:442` вызывается на **каждом** тике оракула WETH и обновляет:

```python
pos.corr_ratio_liq = pos.liq_price / anchor_p  # anchor_p = oracle_price("WETH")
```

Временная шкала false positive при падении ETH на 0.2–0.5%:

```
t0 (breakdown):
  WETH=$3000, weETH=$3180, HF_onchain=1.002
  liq_price = 3180 / 1.002 = 3173.65  (записано в pos.liq_price)
  corr_ratio_liq = 3173.65 / 3000 = 1.05788  (= weETH_ETH / HF)  ← ВЕРНО

t1 (WETH тикает вниз до $2994, -0.2%):
  anchor_p = $2994 (обновлено)
  pos.liq_price = $3173.65 (STALE — liq_price из breakdown при WETH=$3000)
  _update_corr_ratio_liq_watchlist():
      pos.corr_ratio_liq = 3173.65 / 2994 = 1.06000  ← INFLATED (+0.2%)

  oracle_price("weETH") = weETH_ETH * $2994 = 1.06000 * $2994 = $3173.64
  oracle_price("WETH")  = $2994

  _ratio_hf = (3173.64 / 2994) / 1.06000
            = 1.06000 / 1.06000
            = 1.00000  → < HF_EXECUTION_THRESHOLD (1.0 или 0.9997)
            → Gate 11 пропускает → TX → ревёрт

  on-chain HF = weETH_USD_t1 * LT / WETH_USD_t1
              = (weETH_ETH * 2994 * LT) / 2994
              = weETH_ETH * LT / 1.0   ← WETH/USD сокращается
              = 1.002 (не изменился!)
```

**Ключевая формула:** при падении WETH на `δ`, `_ratio_hf = HF_real * (1 - δ)`. Когда `δ > HF_real - 1.0`, `_ratio_hf` падает ниже 1.0.

Для HF=1.002: порог δ = 0.002 (0.2%). Именно это и видно в 4 файрах (WETH падал на 0.2–0.4%).

### Почему on-chain guard (строки 1154–1159) тоже не помогает

Он проверяет `_on_r[0] / _crl_v >= 1.0`:
- `_on_r[0]` = `getRate()` = weETH_ETH ratio ≈ 1.05788
- `_crl_v` = `corr_ratio_liq` = 1.06000 (INFLATED)

```
1.05788 / 1.06000 = 0.99800 < 1.0  → guard не блокирует
```

Оба гейта падают **одновременно** из-за одной и той же inflated `corr_ratio_liq`.

### Доказательство

```
weETH/WETH файры (4 штуки):
  oracle_ratio ∈ [0.9975, 0.9998]  (наш ratio_hf: < 1.0)
  inclusion_ms ∈ [−82ms, +92ms]
  HF@block-1 = HF@block = HF@block+1 = 1.0020 (константно)

SMOKING GUN (22:05:47, inclusion=+92ms):
  TX включён ПОСЛЕ обновления оракула → цена оракула уже обновлена
  on-chain HF@block = 1.0020 → ревёрт неизбежен независимо от расчётного ratio
```

---

## Исправления

### FIX-1: Debt-side on-chain guard для reverse пар (BUG-REVERSE-WSTETH)

**Файл:** `workers/sniper_gates.py` после строки 1159 (блок on-chain ratio guard)

```python
# Existing guard (lines 1154-1159) — works for LST collaterals (weETH, wstETH, rETH)
_on_r = _get_onchain_ratio(coll_symbol)
_crl_v = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
if (_on_r and _on_r[0] > 0 and _crl_v > 0 and _on_r[0] / _crl_v >= 1.0):
    _skip("corr_onchain_not_liq")
    _add_sniper_target(borrower, ttl=10)
    return False

# NEW: FIX-REVERSE-ONCHAIN (2026-06-11): for reverse pairs (coll=WETH/WBTC, debt=LST),
# _get_onchain_ratio(coll_symbol) returns None — no contract to poll for plain WETH.
# Use the debt symbol's on-chain ratio inverted: 1/stEthPerToken ≈ WETH/wstETH.
# Math: (1/wstETH_ETH) / corr_ratio_liq = HF_onchain → blocks when HF >= 1.0.
if _on_r is None and _crl_v > 0:
    _on_r_d = _get_onchain_ratio(debt_symbol)
    if (_on_r_d and _on_r_d[0] > 0
            and (1.0 / _on_r_d[0]) / _crl_v >= 1.0):
        _skip("corr_onchain_not_liq_reverse")
        _add_sniper_target(borrower, ttl=10)
        return False
```

**Математика (WETH/wstETH):**
- `_on_r_d[0]` = `stEthPerToken()` = wstETH_ETH ≈ 1.195
- `corr_ratio_liq = liq_price_WETH / wstETH_USD / HF ≈ 1 / (wstETH_ETH × HF_real)`
- `(1 / 1.195) / (1 / (1.195 × HF_real)) = HF_real`

→ Guard блокирует ровно когда `HF_real ≥ 1.0`, пропускает когда `HF_real < 1.0`. Идеально.

**Покрытие:** WETH/wstETH, WETH/weETH, WETH/rETH — все обратные пары, где `debt_symbol` является LST с on-chain ratio в `_RATIO_CONTRACTS`.

---

### FIX-2: Ratio-invariant corr_ratio_liq для LST коллатерала (BUG-WETH-LIQPRICE-STALE)

**Файл:** `workers/price_worker.py` в функции `_update_corr_ratio_liq_watchlist` (строка ~506)

```python
# OLD (строка 506):
pos.corr_ratio_liq = pos.liq_price / anchor_p

# NEW (FIX-CORR-RATIO-INVARIANT, 2026-06-11):
# For LST collaterals (weETH, wstETH, rETH) with known on-chain staking ratio,
# compute corr_ratio_liq directly from the ratio rather than mixing stale
# USD liq_price with live anchor price.
# When WETH drops, liq_price (set at old WETH) / new_WETH = inflated ratio →
# _ratio_hf = HF_real × (WETH_new/WETH_old) → false fire when WETH drops > HF-1.
# Using on-chain ratio: corr_ratio_liq = LST_ETH_onchain / HF_onchain is WETH-invariant.
_on_r = _onchain_ratios.get(coll_sym)   # (LST_ETH_ratio, timestamp)
_hf_oc = getattr(pos, "onchain_hf", 0.0) or 0.0
_hf_age = _now - getattr(pos, "onchain_hf_at", 0.0)
if _on_r and _on_r[0] > 0 and _hf_oc > 0 and _hf_age < 30.0:
    pos.corr_ratio_liq = _on_r[0] / _hf_oc
else:
    pos.corr_ratio_liq = pos.liq_price / anchor_p  # fallback if onchain_hf stale
```

**Математика:**
- Новая формула: `corr_ratio_liq = weETH_ETH_onchain / HF_onchain`
- `_ratio_hf = (oracle_weETH / oracle_WETH) / (weETH_ETH / HF) = weETH_ETH_oracle / weETH_ETH_onchain × HF`
- Когда `weETH_ETH_oracle ≈ weETH_ETH_onchain`: `_ratio_hf ≈ HF` — не зависит от WETH/USD
- On-chain guard: `_on_r[0] / corr_ratio_liq = weETH_ETH / (weETH_ETH / HF) = HF` → блокирует при HF ≥ 1.0

**Fallback:** Если `onchain_hf` старше 30с (нет свежего getUserAccountData), используется старая формула `liq_price / anchor_p`. Это безопасно — при стале onchain_hf атак-воркер не должен активно файрить такую позицию.

---

## Граничные случаи и что НЕ меняется

### weETH/WETH: genuine liquidation не затронута

При реальной ликвидации (weETH depeg, staking slash, чистый ratio drop):
- `_on_r[0]` = новый, более низкий weETH_ETH
- `corr_ratio_liq` обновляется: `weETH_ETH_old / HF_old → weETH_ETH_new / HF_new` (или из атак-воркера)
- `_ratio_hf = weETH_ETH_new / corr_ratio_liq` < 1.0
- On-chain guard: `weETH_ETH_new / (weETH_ETH_threshold / HF_liq) < 1.0` → не блокирует

Оба гейта корректно пропускают настоящую ликвидацию.

### WETH/wstETH: genuine liquidation (yield accumulation)

При реальной ликвидации (wstETH ratio растёт до threshold):
- `stEthPerToken()` вырос до нового значения
- `1 / stEthPerToken_new` ниже `corr_ratio_liq` → guard не блокирует → fire ✓

### Что остаётся в покрытии FIX-2.2 (corr_http_not_confirmed)

FIX-2.2 (строки 1066–1077) остаётся в силе: для path_a (без oracle_confirmed) всё ещё требуется HTTP-подтверждённый ratio ниже threshold. FIX-2 только устраняет накопление ошибок в `corr_ratio_liq` — это ортогональная защита.

### FIX-4.7 (corr_usd_safety_guard) для weETH/WETH

FIX-4.7 (строки 1085–1091) применяется к парам с `debt="WETH"` (включая weETH/WETH). После FIX-2, `corr_ratio_liq` будет корректным → `_ratio_hf ≈ HF_real` → FIX-4.7 не нужно будет компенсировать inflated threshold. Оставляем как есть — второй рубеж защиты.

---

## Связанные баги (референс)

| Баг | Пара | Дата | Описание | Статус |
|-----|------|------|----------|--------|
| BUG-WETH-REVERSE | WETH/wstETH | 2026-06-08 | oracle_confirmed bypasses coll ws-check | Fixed (FIX-4.5) |
| BUG-CROSS-LST | weETH/wstETH | 2026-06-09 | _update_corr skips cross-LST | Fixed (BUG-CROSS-LST) |
| BUG-CORR-ONCHAIN | wstETH/WETH | 2026-06-07 | ws_lead bypass removed from on-chain guard | Fixed |
| **BUG-REVERSE-WSTETH** | **WETH/wstETH** | **2026-06-10** | **No on-chain guard for WETH collateral** | **Fixed 2026-06-11 (FIX-1, deploy pending)** |
| **BUG-WETH-LIQPRICE-STALE** | **weETH/WETH** | **2026-06-10** | **Stale liq_price inflates corr_ratio_liq on WETH tick** | **Fixed 2026-06-11 (FIX-2, deploy pending)** |

---

## Тест-план

### Unit-тест FIX-1 (debt-side guard)

```python
# Scenario: WETH/wstETH, HF=1.004 (above liq threshold)
pos.corr_ratio_liq = 1.0 / (1.195 * 1.004)  # ≈ 0.8332
# _get_onchain_ratio("WETH") = None
# _get_onchain_ratio("wstETH") = (1.195, now)  # stEthPerToken
assert (1.0 / 1.195) / 0.8332 >= 1.0   # = 1.004 → должен блокировать

# Scenario: genuine liquidation, HF=0.998
pos.corr_ratio_liq = 1.0 / (1.196 * 0.998)  # wstETH grew, HF below 1
# (1/1.196) / corr_ratio_liq = 0.998 < 1.0 → не блокирует ✓
```

### Unit-тест FIX-2 (ratio-invariant corr_ratio_liq)

```python
# t0: weETH_ETH=1.058, HF=1.002
# _onchain_ratios["weETH"] = (1.058, now)
# pos.onchain_hf = 1.002, pos.onchain_hf_at = now - 5.0
_update_corr_ratio_liq_watchlist("WETH")
assert abs(pos.corr_ratio_liq - 1.058/1.002) < 0.0001  # ≈ 1.05589

# t1: WETH drops -0.3%, weETH_ETH unchanged, onchain_hf unchanged
# Re-run update
_update_corr_ratio_liq_watchlist("WETH")
assert abs(pos.corr_ratio_liq - 1.058/1.002) < 0.0001  # НЕ меняется (WETH-invariant)

# _ratio_hf с новыми ценами: oracle_weETH = 1.058 * WETH_new, oracle_WETH = WETH_new
# _ratio_hf = (1.058 * WETH_new / WETH_new) / (1.058/1.002) = 1.002 → > 1.0 → не файрит
```

### E2E: мониторинг после деплоя

1. Задеплоить FIX-1 + FIX-2
2. Наблюдать `corr_onchain_not_liq_reverse` в логах при падении ETH > 0.3%
3. Убедиться что `corr_onchain_not_liq` для weETH/WETH теперь стабильно коррелирует с HF_onchain > 1.0
4. Нет ревёртов `not_liquidatable` для WETH/wstETH и weETH/WETH при следующем ETH проливе

---

## ADDENDUM 2026-06-11 (пост-деплой): настоящий корень — _RATIO_CONTRACTS никогда не работал

После деплоя FIX-1/FIX-2 (11:53 UTC) ревёрты продолжились (12:22 WETH/wstETH ×3,
12:32 wstETH/WETH + weETH/WETH, 13:33 weETH/WETH — все inclusion<0, триггеры
oracle_lag/cache_drift). Диагностика выявила корень, обесценивавший ВСЕ ratio-guard'ы:

**`_RATIO_CONTRACTS` указывал на бридженные токены Arbitrum, у которых НЕТ методов
`getRate()`/`stEthPerToken()`** — это методы mainnet-контрактов. Каждый вызов ревертил
(`ContractLogicError`, проверено с сервера через 3 независимых RPC), воркер глотал
ошибку в `except: pass` → **`_onchain_ratios` был пуст с момента написания кода**:

- Старый on-chain guard gate 11 НИКОГДА не срабатывал (0 скипов `corr_onchain_not_liq`
  за всю историю — «Trust it unconditionally» доверял несуществующим данным).
- FIX-1 (debt-side guard) инертен: `_get_onchain_ratio(debt_symbol)` тоже None.
- FIX-2 всегда падал в fallback (старая формула), и даже fallback не отрабатывал:
  age-guard FIX-3-A (`liq_age >= 15s → skip`) стоял ДО ratio-ветки, а у боевых позиций
  liq_age = 33-34s на момент файра → `corr_ratio_liq refresh` 0 раз за 40 минут.
- Метки ревёртов сходятся: `cache_drift` = else-ветка тригер-классификатора
  (нет ratio-данных) + liq_age≥30; `oracle_lag` = то же + liq_age<30.

### FIX-RATIO-SOURCE (2026-06-11)

Правильный источник — **price adapters самого Aave Oracle** (найдены on-chain через
`AaveOracle.getSourceOfAsset(token)`, AaveOracle `0xb56c2F0B653B2e0b10C9b928C8580Ac5Df02C7C7`).
У каждого адаптера (CLSynchronicityPriceAdapter, "Capped X / Y(ETH) / USD") есть
`getRatio()` (int256, 18 dec) — ровно тот LST/ETH ratio, который Aave использует в HF:

| Символ | Адаптер | getRatio() 2026-06-11 |
|--------|---------|----------------------|
| wstETH | `0xb4a28DF1b926646f94e6fE6f15828c491b4def5F` | 1.236779 |
| weETH  | `0x258a576895DC50c990500775d6591ff2D52059f2` | 1.096787 |
| rETH   | `0x0E82D4e66B8C41c532184BCd0d89781c0040d07A` | 1.165124 |

Изменения (`workers/price_worker.py`):
1. `_RATIO_CONTRACTS` → адаптеры Aave + `getRatio`; добавлен rETH (раньше отсутствовал).
2. `except: pass` в `_onchain_ratio_worker` → throttled-лог `ONCHAIN_RATIO_FAIL`
   (первый fail + каждый 40-й) — этот класс отказов больше не невидим.
3. `_update_corr_ratio_liq_watchlist`: age-guard FIX-3-A перенесён ВНУТРЬ fallback-ветки —
   ratio-инвариантный путь не зависит от liq_price и не должен глушиться её возрастом.
   Cross-LST skip остался до обеих веток (ratio-формула тоже только для debt==anchor).

Тесты: +2 в `tests/test_corr_reverse_false_positive.py` (ratio-путь при stale liq_price;
fallback по-прежнему заблокирован при stale liq_price + stale onchain_hf).

---

## ADDENDUM 2 (2026-06-11): два рассинхрона в пути исполнения LST/WETH-партиалов

Полная перепроверка пути ликвидации corr-пар (запрос «готовы ли брать такие позиции,
они зависят от глубины пула, планировали брать доступную часть») выявила два структурных
разрыва между сайзингом партиала и фактической on-chain calldata. Деньгами защищены
(`min_profit_wei` floor + revert несуществующей функции = без потерь), но крупную
weETH/WETH или wstETH/WETH ликвидацию надёжно не взять до фикса.

### Gap 1 (FIX-VENUE-PRECALLDATA): pre_calldata игнорировал swap_venue

`profit_simulator` сайзит партиал по **сумме Camelot+Fluid** (venue=split/camelot/fluid)
или UniV3×concentration (venue=uniswap). Но `position_breakdown_worker` кодировал
`pre_calldata` всегда через плоский `liquidate()`/`liquidateBalancerDebt` с **одним**
UniV3 swap_path, игнорируя `swap_venue`. На `Position` нет поля venue. Итог: партиал
$628k (Camelot $162k + Fluid $528k) исполнялся одним свопом через пул weETH/WETH
fee=3000 (~$473k TVL) → contract `min_profit` guard → revert.

**Фикс:** breakdown строит `pre_calldata` тем же venue-aware `_build_liq_calldata`,
что и `decision_worker`, под тот venue, под который посчитан партиал. Вызов с
`deadline=0` — pre_calldata пресайнится и стреляет позже по триггеру цены, 30s-экспирация
`_tx_deadline()` (для немедленного decision-пути) ревертила бы `FL: EXPIRED`; `deadline==0`
отключает `checkDeadline` (контракт: `require(deadline==0 || block.timestamp<=deadline)`).
Для non-LST пар (WETH/USDC и т.п.) venue=uniswap/balancer → тот же плоский путь, что и
раньше — без регрессий.

### Gap 2 (FIX-VENUE-RESIDUAL): venue-aware путь звал удалённую функцию

`_build_liq_calldata` для `venue==camelot` + `debt==WETH` (пустой tail) кодировал
`liquidateCamelotResidual` — функция удалена из v19 (`-OP_CAMELOT_RESIDUAL_LIQ`),
селектор `e6508066` отсутствует в задеплоенном байткоде (проверено on-chain) → revert.
weETH/WETH и wstETH/WETH (debt==WETH) — ровно эти пары.

**Фикс:** ветка camelot всегда использует `liquidateCamelot` с `tail` (пустым при
debt==WETH). Подтверждено по исходнику контракта (`_executeCamelotLiquidation`):
при пустом tail Step 3 (WETH→debt) пропускается, `exactInputSingle` свопит весь
collateral→WETH, финальный `require(finalBalance >= repay + minProfit)` держит профит.
Импорт `encode_liquidate_camelot_residual` удалён.

**Файлы:** `workers/decision_worker.py` (`_build_liq_calldata` +param `deadline`, ветка
camelot), `workers/position_breakdown_worker.py` (venue-aware pre_calldata).
**Тесты:** +4 в `test_corr_reverse_false_positive.py` (camelot-селектор не residual,
tail пустой при debt==WETH, deadline=0 для presign / now+30 для decision, venue=split
селектор, breakdown использует venue-aware билдер).

---

## Деплой

```bash
rsync -av --delete \
  --exclude='__pycache__' --exclude='.env' \
  --exclude='logs/' --exclude='venv/' \
  --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
  --exclude='contracts/' \
  -e "ssh -i /Users/tehnoezh/Documents/Radar/liquidation_engine_v2/le-key.pem" \
  liquidation_engine_v3/ ubuntu@3.21.95.71:/opt/radar/

ssh -i ... ubuntu@3.21.95.71 "sudo systemctl restart radar"
sudo journalctl -u radar -f
```

Проверить в логах:
- `[PRICE] corr_ratio_liq refresh:` — убедиться что теперь использует onchain ratio
- `corr_onchain_not_liq_reverse` — первые блокировки для WETH/wstETH при yield accumulation

---

# ДОПОЛНЕНИЕ 2026-06-12: рецидив weETH/WETH 0x4B9859dF — форензика двух ревёртов 06-11

**Инциденты:** 18:08:30 (tx `db179cba…`, inclusion=−113ms) и 20:41:01–02
(tx `9147827a…` block 472492546 inclusion=+1ms; tx `1059a86d…` block 472492549
inclusion=+102ms). Оба HF=0.9974/0.9989, профит ~$21.2k, причина `not_liquidatable`,
trigger=ratio_depeg. **Оба фаера — ДО деплоя FIX-ROUND-NS (20:53).**

## On-chain факты (Alchemy archive, блоки 472492545–549)

| Параметр | Наша модель (fire) | On-chain (Aave) |
|---|---|---|
| HF | 0.998902 | **1.002019** (и до, и после нового WETH-раунда) |
| weETH price | 1828.6644 (кэш) | 1828.6644 (совпали) |
| WETH price | 1668.4525 (calldata round 161542) | **1667.2920** (старый round) |
| ratio coll/debt | 1.096025 | 1.096787 (getRate-адаптер) |
| corr_ratio_liq | 1.097229 (= liq 1829.40 / 1667.292) | честный = R/HF = 1.094577 |

Позиция была **реально не ликвидируема**. Ошибка модели −0.31% = три слагаемых,
все — следствия отравления `_oracle_round_id` (FIX-ROUND-NS, см.
`2026-06-11_WS_LEAD_LST_STUCK_AUDIT.md`):

1. **+0.24% — заражённый corr_ratio_liq.** Breakdown за 19s до фаера посчитал
   `liq_price=1829.40` от stale-high confirmed-снапшота weETH (~1830.1 — composite
   по WETH старого HTTP-цикла). Подтверждение: после ревёрта свежий breakdown дал
   `liq=1826.25`, `oracle_ratio=1.00202` — в точности on-chain HF
   (`liq_gate_skips` 20:51–20:53).
2. **−0.07% — рассинхрон ног:** числитель weETH — старый composite, знаменатель
   WETH — свежая calldata. WS-пересчёт composite был мёртв (отравление).
3. **−0.06% — market-ratio Chainlink (1.09617) vs Aave getRate-адаптер (1.096787).**

## Почему фиксы BUG-CORR-REVERSE не остановили фаер

- **FIX-CORR-RATIO-INVARIANT был немым в проде:** `_update_corr_ratio_liq_watchlist`
  вызывается из WETH-ветки `_handle_log` — она умирала на `if not _accepted: return`
  ДО вызова (отравление round_id). Инвариантный corr_ratio_liq никогда не писался
  на WETH-тиках; работал только заражённый breakdown-путь.
- **corr_onchain_not_liq самоссылочен:** 1.0968/1.097229 = 0.9996 < 1.0 — guard
  делит честный on-chain ratio на заражённый corr_ratio_liq → нейтрализован.
- **corr borderline (hf=0.9989 ∈ [0.995,1.0), профит $21k) скипнулся** из-за
  `is_oracle_pending(weETH)`: в 20:41:01 висел fallback-пендинг weETH от ЧУЖОГО
  фида (P1-4, карта forwarder→symbol). Одна getUserAccountData остановила бы оба фаера.
- corr_ws_prefire_block прошёл честно: round 161542 реально лёг в блоке 472492530,
  за 16 блоков до fire#1 — sentinel logs_committed и inclusion=+1ms корректны.

## НОВОЕ СИСТЕМНОЕ ОТКРЫТИЕ: SVR/DualAggregator apply-lag

WETH-фид Aave (`0xbD41…2C00`, DualAggregator) **применяет цену с задержкой после
AnswerUpdated**: инцидентный round 161542 — event block 472492530, применение в
AaveOracle только с блока **472492653 → лаг 123 блока (~31s)**. Соседние раунды:
~2s и (возможно) >100s — лаг переменный. Весь confirm-стек (round_seen, sentinel,
inclusion-метрика) считает «AnswerUpdated = Aave видит цену» — **для SVR-фида это
неверно**. Для corr-пар HF-нейтрально (ratio-инвариант), но для не-corr позиций с
WETH-ногой мы можем стрелять за десятки секунд до применения цены — объясняет класс
«inclusion>0 not_liquidatable» (вероятно и weETH/WETH $44k кейс 05-26).

## Статус

Слагаемые 1–2 закрыты деплоем FIX-ROUND-NS + FIX-WETH-LST-SYNC (2026-06-11 20:53).
Остаточные дыры закрыты 2026-06-12 (задеплоено):

1. **FIX-BORDERLINE-FALLBACK (P0, sniper_gates):** `_authoritative_pending()` —
   fallback-пендинги (`is_oracle_pending_fallback`, чужие фиды на shared forwarders)
   больше не подавляют borderline on-chain проверку (обе: corr и USD). Одна
   getUserAccountData остановила бы оба ревёрта 0x4B98.
2. **FIX-SVR-APPLY (P0, config + sniper_gates):** аудит typeAndVersion() по всем
   CHAINLINK_FEEDS → `DUAL_AGGREGATOR_ASSETS = {WETH, WBTC, LINK, ARB, AAVE}`
   (ratio-фиды LST, tBTC, GMX — обычные OCR2). Новый гейт перед Gate 12b: для
   Dual-актива fire требует ПРИМЕНЁННУЮ цену (`AaveOracle.getAssetPrice`, кэш 1s,
   async-fetch по образцу borderline) ниже liq×threshold; debt-side зеркало —
   applied выше debt_liq×margin. Пре-евент НЕ исключён: для Dual fire в pending-окно
   корректен только когда предыдущая применённая цена уже ниже liq. При смене
   applied-цены — `notify_update(asset)`: scan_loop просыпается в МОМЕНТ применения
   (стреляем первыми в правильный блок, а не в событие за 2-31s до него).
   Skip-reasons: `svr_applied_unknown`, `svr_price_not_applied`.
3. **FIX-CRL-DIVERGE (P1, sniper_gates):** перед corr_onchain_not_liq guard'ом
   corr_ratio_liq сверяется с инвариантом R_onchain/HF_onchain (onchain_hf fresh
   <30s); расхождение >0.1% → самокоррекция pos.corr_ratio_liq (лог CRL_DIVERGE).
   Чинит и guard (был самоссылочно нейтрализован), и будущие fires.
4. **FIX-REVERTED-TRANSMIT (P2, price_cache + sniper_oracle):**
   `clear_oracle_pending_price(asset)` при receipt committed=False (реверт transmit /
   чужой хеш) в обоих путях (_oracle_poll_and_fire, _oracle_poll_sentinel) —
   фантомная цена не кормит PRE_EVENT depth-guard.

Тесты: `tests/test_svr_apply_fixes.py` (10: SVR-гейт fire/block/unknown/non-dual,
authoritative-pending, CRL-diverge инцидент-сценарий + честный CRL, clear pending
price). conftest: gates_open + `applied_price` (дефолт = oracle, гейт открыт).

---

# СЛЕДУЮЩИЙ ЭТАП 2026-06-12: predictive apply-fire (SVR edge без аукциона)

Полная механика SVR/DualAggregator — `2026-06-12_SVR_DUAL_AGGREGATOR_MECHANICS.md`.
Краткая основа для этого этапа:

- Apply-момент **детерминирован**: AaveOracle начинает читать primary-раунд с
  первого блока, где `block.ts > event_block.ts + cutoffTime` (cutoffTime=30s,
  owner менял 10s→30s — слушать `CutoffTimeSet`). Apply-транзакции НЕ существует.
- Прямые чтения агрегатора (наши getLogs/receipt/latestRoundData) видят свежий
  раунд сразу → конкуренты, читающие так, стреляют на 30s раньше в
  not_liquidatable. Кто поллит getAssetPrice — опаздывает на TTL поллинга (Gate 12s).
- 9% раундов разлочиваются досрочно (+1-3s) через SVR `transmitSecondary` (Atlas
  FastLane OEV, `0x8ad1aE9D`, selector `4317ca01`) → событие
  `SecondaryRoundIdUpdated` (topic `0x8d530b9d`). Солверы НЕ бандлят ликвидации.

## Дизайн `svr_apply_scheduler` (новый воркер)

**Цель:** для Dual-активов (WETH/WBTC/LINK/ARB/AAVE) выстрелить присайном ровно в
apply-блок — раньше всех, кто ждёт getAssetPrice, и не раньше Aave (иначе revert).

**Старт (bootstrap):** для каждого `DUAL_AGGREGATOR_ASSETS`:
1. proxy(config) → `aggregator()` → DualAggregator addr;
2. подтвердить `typeAndVersion()` == DualAggregator (иначе drop из набора —
   защита от смены типа фида);
3. прочитать стартовый `cutoffTime` (нет геттера — взять из последнего
   `CutoffTimeSet` лога; fallback 30s) и подписаться на будущие `CutoffTimeSet`.

**Источник apply-времени:** primary `AnswerUpdated` агрегатора — у нас он уже
приходит двумя путями: (а) sequencer_feed calldata-декод (~250ms до инклюжена),
(б) oracle WS/getLogs. Берём ts блока события (sequencer_feed знает block, либо
get_block по blockNumber из лога). `apply_ts = event_block_ts + cutoff`.
`apply_deadline = apply_ts + 1` (строго `>`, +1 блок запас ≈0.25s).

**Планировщик:** на каждый новый primary-раунд Dual-актива регистрируем
`(asset, round, apply_ts)`. Фоновый цикл спит до `apply_ts`, затем:
- верифицирует `AaveOracle.getAssetPrice(asset)` == новая цена (ground truth,
  тот же путь что Gate 12s) — НЕ стреляем по таймеру вслепую;
- если применилось → `notify_update(asset)` + сид applied-cache → scan_loop /
  sniper gates берут позиции по уже-применённой цене (Gate 12s PASS).
Стрельбу выполняет существующий gate chain (presign уже готов из attack-window),
scheduler только будит в точный момент. Никакого дублирования fire-логики.

**Досрочный unlock (9%):** WS-подписка на `SecondaryRoundIdUpdated` по всем Dual-
агрегаторам + детект Atlas metacall (`to=0x8ad1aE9D`, sel `4317ca01`) в
sequencer_feed → при unlock-событии для раунда отменяем таймер +30s и будим
немедленно (apply уже произошёл).

**Gate 12s — остаётся** страховочной сеткой: даже если scheduler промахнётся
(RPC-glitch, рестарт), Gate 12s не пустит fire по непримененной цене. Scheduler
даёт ТОЧНОСТЬ ПЕРВЕНСТВА (wake в apply-блок), Gate 12s — КОРРЕКТНОСТЬ.

**Что осознанно НЕ делаем:** не участвуем в SVR-аукционе (солверы ликвидации не
бандлят — пост-unlock гонка открыта, наши 2ms решают); не хардкодим cutoff
(слушаем событие); не стреляем по таймеру без on-chain верификации applied-цены.

Реализация — этим же коммитом; тесты на формулу apply_ts, bootstrap-фильтр по
typeAndVersion, реакцию на CutoffTimeSet и unlock.

---

# ФОРЕНЗИКА НОЧИ 2026-06-12 + FIX-CORR-DEEP-VERIFY (остаточный зазор класса 2)

Запрос: что было ночью до деплоя scheduler, покрыли ли фиксы все ревёрты.

## On-chain верификация всех ночных ревёртов

Проверены HF и наличие конкурента для всех крупных ревёртов ночи 06-11→06-12.
**Ни одной реальной упущенной ликвидации** — все заёмщики HF>1.0, никто из
конкурентов их не ликвидировал. Потеряли газ на фантомах, не деньги.

| Время | Заёмщик | Пара | Модель hf | Aave HF | Конкурент | «Профит» |
|---|---|---|---|---|---|---|
| 03:44 | 0x4b441cd7 | weETH/WETH | 0.957 | **1.010** | нет | $44817 |
| 03:44 | 0x3f60008D | weETH/WETH | 0.963 | **1.016** | нет | $44817 |
| 03:44 | 0x0Aef04D9 | weETH/WETH | — | **1.028** | нет | $13340 |
| 03:44 | 0x75C0e408 | weETH/WETH | — | **1.010** | нет | $5017 |
| 21:13–00:26 | 0x4B9859dF | weETH/WETH | ~0.997 | **1.002** | нет | $21k (зомби $587k) |
| 03:44 | 0x34fB5E72 | wstETH/WETH | — | **1.010** | нет | $522 |

## Три класса ревёртов и покрытие фиксами

1. **non-corr Dual-актив SVR** (корень 0x4B98 кэш-отравление) — ✅ ПОКРЫТ
   (ROUND-NS + WETH-LST-SYNC + Gate 12s + svr_apply_scheduler).
2. **corr-пары weETH/WETH, wstETH/WETH «ratio_depeg» (single sniper_loop)** —
   ⚠️ остался зазор. Батч 03:44 был ПОСЛЕ деплоя corr-фиксов (PID 1130104,
   CRL_DIVERGE сработал 87× за ночь — механизм жив) и всё равно фантомно стрельнул.
3. **batch execution (contract_revert empty_revert_data + swap_oog oog_pre_filter)** —
   ❌ НЕ покрыт (Balancer FL сайзинг + batch gas-оценка, отдельный класс).

## Корень зазора класса 2 (почему guard'ы не сработали 03:44)

Модель: corr_ratio_hf=0.957, Aave HF=1.010 → corr_ratio_liq завышен ~6%
(stale breakdown liq_price на WETH-каскаде). Гейт `corr_onchain_not_liq`
структурно НЕ ловит это: он считает `_on_r[0]/_crl_v >= 1.0`, где _on_r —
on-chain weETH ratio, _crl_v — заражённый corr_ratio_liq. Поскольку
corr_ratio_hf = oracle_ratio/_crl_v ≈ on-chain_ratio/_crl_v, гейт получает
≈ тот же 0.957 < 1.0 → НЕ блокирует. Единственный механизм, чинящий
corr_ratio_liq — CRL-DIVERGE — требует свежий onchain_hf (<30s), которого у
новых позиций (0x4b441cd7, 0x3f60008D впервые в каскаде) НЕ было. Borderline
getUserAccountData verify применялся только к полосе [0.995,1.0), а тут «глубокий»
0.957 → on-chain проверка пропускалась → выстрел по неверной модели.

## FIX-CORR-DEEP-VERIFY (P0, sniper_gates)

Для ЛЮБОЙ corr-fire (не только borderline-полосы), когда НЕТ свежего on-chain
HF-подтверждения (`onchain_hf` несвежий/отсутствует, age ≥ SWEEPER_HF_MAX_AGE_SEC),
требуем getUserAccountData (Aave HF = ground truth) перед выстрелом:
- кэш corr-borderline HF<1.0 свежий → fire (подтверждено);
- кэш HF≥1.0 → SKIP "corr_deep_not_liq";
- кэша нет → async getUserAccountData + SKIP "corr_deep_unverified" + requeue
  (фоновая проверка при HF<1 будит scan_loop через ~10ms → следующий тик стреляет).
Обходы (реальный депег НЕ тормозим): `_sweep_ok` (onchain_hf<1 ≥2 блока) обходит
весь oracle-блок выше; свежий `onchain_hf<1.0` → fire без verify (это и есть Aave HF).
Стоимость: ~5-10ms (один eth_call, Ohio RTT 2ms) только на первом выстреле
холодной/новой corr-позиции; горячие (attack_refresh сеет onchain_hf каждые ~10s)
проходят без задержки. Газ-цена фантома + cooldown >> 10ms.

Тесты: tests/test_corr_deep_verify.py — инцидент-сценарий 03:44 (deep ratio +
stale onchain_hf → block until on-chain verify), bypass при свежем onchain_hf<1,
bypass sweeper, cached-HF<1 → fire.

## Класс 3 (batch) — отдельной задачей

contract_revert empty_revert_data (Balancer FL nested на крупных партиалах ~$618k)
и swap_oog oog_pre_filter (batch gas>1M) — execution-слой, требует отдельного
аудита batch-пути (_try_execute_batch_aio / liquidateManyBalancer сайзинг). НЕ
входит в этот фикс.

---

# КЛАСС 3 (batch execution) — РАЗОБРАН И ЗАКРЫТ 2026-06-12

Два независимых корня под «empty_revert_data» и «swap_oog: oog_pre_filter».

## Issue A — FIX-BATCH-OOG-DEAD-DECODE: мёртвый decode → ложный 24h блок

`_classify_revert` помечает batch-ревёрт с gas≥900k как `oog_pre_filter`; затем
ratio-based фикс (BUG-BATCH-OOG-MISCLASSIFY) должен поднять порог до 90% реального
gas-лимита, декодируя raw_tx через `eth_account.Account.decode_transaction`. Но
**этого метода НЕТ в eth_account 0.13.7** (подтверждено: `hasattr=False`) → каждый
вызов AttributeError → except → `_oog_threshold` остаётся 900k. Итог: ВСЕ батч-ревёрты
x3-x5 (gas 0.83-1.29M штатно — это нормальный расход 3-5 ликвидаций, НЕ OOG) ложно
классифицировались `swap_oog` → **24h блок заёмщика**. Логи ночи подтверждают:
`SWAP_OOG detected gas=935318/1058324/1273291 → 24h block` — все ниже своего
90%-лимита. Вред: позиция блокируется на сутки; станет реально ликвидируема —
ослепли. И сами ревёрты были фантомами (HF>1.0).

Фикс: газ-лимит берём из РАЗМЕРА батча (`item.batch_borrowers`, данные уже есть),
зеркало `_est_gas=100k+N*500k`. Хелпер `_oog_threshold_for_batch(N)` =
`max(900k, (100k+N*500k)*0.9)`: x3→1.44M, x4→1.89M, x5→2.34M, single→1.08M.
Реальный OOG (gas у лимита) ловится; штатный батч-ревёрт остаётся `revert`
(retryable, не 24h).

## Issue B — FIX-BATCH-CORR-DEEP-VERIFY: фантомы в batch (зеркало класса 2)

`_batch_corr_member_ok` (per-member B-5 corr-gate) имеет ТУ ЖЕ дыру, что single-path
до FIX-CORR-DEEP-VERIFY: шаги 2/5 делят на `corr_ratio_liq` и наследуют его ошибку
(03:44: model ratio 0.957, Aave HF 1.010 — заражённый _crl). batch стреляет
fire-or-drop без async getUserAccountData → фантомные члены проходили → batch fire →
`empty_revert_data` (Balancer nested callback обрезает not_liquidatable до пустых
данных) ИЛИ gas>900k → ложный swap_oog (Issue A).

Фикс: для corr batch-члена требуем НЕЗАВИСИМОЕ on-chain HF<1 подтверждение —
свежий `onchain_hf` (<SWEEPER_HF_MAX_AGE_SEC, от attack_refresh) ИЛИ corr-borderline
кэш HF<1. Нет — член дропается из batch (`return False`) и подхватывается single-path
с полным async deep-verify. Свежий onchain_hf≥1 → дроп (Aave говорит не ликвидируема).
Реальные ликвидации не теряем: горячие позиции (attack_refresh каждые ~10s) имеют
свежий onchain_hf<1 → батчатся; фантомы → дропаются.

## Покрытие класса 3

empty_revert_data — корень Issue B (фантомные corr-члены), закрыт. swap_oog
oog_pre_filter — корень Issue A (мёртвый decode), закрыт. Оба были на фантомных
позициях (HF>1.0) — реальных ликвидаций класс 3 не стоил.

Тесты: tests/test_batch_oog_classify.py (7: пороги x3/x4/x5/single по факт. gas
ночи, реальный OOG ловится, single mid-gas retryable, floor 900k) +
test_phase5_fixes TestBatchCorrMemberOk обновлён (+2 deep-verify: дроп без свежего
onchain_hf, дроп при onchain_hf≥1). Полный набор: 197 passed, 2 предсуществующих fail.

---

# FIX-SVR-LST-COMPOSITE (2026-06-12): скрытый зазор LST/стейбл пар (найден при итоговом аудите)

При итоговой проверке готовности corr-пар найден РЯДОМ лежащий зазор (не corr, но
те же LST-активы). On-chain подтверждено: AaveOracle.getAssetPrice(weETH) флипается
в ТОМ ЖЕ apply-блоке, что и WETH:

| block | Aave weETH | Aave WETH | implied ratio |
|---|---|---|---|
| 472492545 | $1828.6644 | $1667.2920 | 1.096787 |
| 472492600 | $1828.6644 | $1667.2920 | 1.096787 |
| **472492653** | **$1829.9372** | **$1668.4525** | 1.096787 |

LST-источник Aave — адаптер rate×ETH/USD, где ETH/USD = тот же bD41 DualAggregator
(SVR). Значит цена LST-композита для Aave наследует 30s SVR-задержку WETH.

**Зазор:** пары LST-коллатерал / стейбл-долг (weETH/USDC, wstETH/USDC, rETH/USDT) —
НЕ corr (USD-долг, идут мимо ratio-ветки, _oracle_p задан), их Aave-цена SVR-задержана,
а Gate 12s проверял только `coll in DUAL_AGGREGATOR_ASSETS = {WETH,WBTC,LINK,ARB,AAVE}` —
LST там НЕ было. При падении WETH такая позиция могла стрельнуть фантомом
not_liquidatable (наша свежая weETH < Aave-задержанной weETH → наш HF ниже). Ночью
06-12 не сработало (LST/стейбл позиций у HF=1 в момент движения не было), но зазор
реальный и латентный.

corr-пары LST/WETH этим НЕ затронуты: ratio coll/debt сокращает WETH/USD → SVR
ratio-нейтрален (и в коде _oracle_p=None в corr-ветке → Gate 12s к ним не применяется).

**Фикс:** `SVR_AFFECTED_ASSETS = DUAL_AGGREGATOR_ASSETS ∪ {weETH, wstETH, rETH}`;
Gate 12s (coll- и debt-side) использует его вместо DUAL_AGGREGATOR_ASSETS. Применённая
цена берётся через getAssetPrice(LST_token) — отражает задержку (подтверждено).
svr_apply_scheduler: при APPLIED WETH дополнительно сеет applied-цены LST-композитов
(флипаются в том же блоке) → LST/стейбл пары получают тот же предиктивный wake в
apply-блок, а не ждут 1s async-поллинга.

Тесты: test_svr_apply_fixes +2 (weETH/USDC gated при applied>liq, fires при applied<liq).
Полный набор: 199 passed, 2 предсуществующих fail.
