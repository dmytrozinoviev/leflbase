# Missed Liquidations — Coverage Analysis (IN_DB_NOT_WATCHLISTED + WATCHED_NO_ATTEMPT)

**Дата:** 2026-06-26  
**Источник:** liquidations_1782367396_1782453856.csv  
**Блоки:** 1782367396 – 1782453856 (~6 часов после рестарта)

Параллельный анализ к `2026-06-26_GATE12_SVR_BLOCK_ANALYSIS.md` (Gate 12 / SVR баги).  
Здесь — две оставшиеся категории пропущенных ликвидаций.

---

## IN_DB_NOT_WATCHLISTED (15 позиций)

### Данные

| Pair | gross_profit | take | delta_blocks |
|------|-------------|------|--------------|
| WBTC/USDT | $1.47 | **$1.44** | 5 |
| WBTC/USDT | $0.07 | $0.05 | 10 |
| LINK/USDC.e | $0.07 | $0.05 | 24 |
| WETH/USDC.e | $0.06 | $0.04 | 16, 19, 102 |
| WETH/USDC.e | $0.06–$0.07 | -$0.19–-$0.20 | 43 (×9) |

### Корень: deep scan starvation

Заёмщики есть в `borrowers` (DB), но не в `watchlist_cache`. Значит их HF не обновлялся
достаточно долго, чтобы попасть под `HF_WATCHLIST_THRESHOLD = 1.30` при последнем скане.

Причина: `get_deep_scan_borrowers` с `LIMIT 10000 ORDER BY last_seen DESC`.  
При 26k active borrowers → 79% не сканировались более 7 дней.  
Во время cascade WBTC/WETH падает → позиции становятся ликвидируемыми, но движок их не видит.

`WBTC/USDT $1.44` (delta_blocks=5 = ~1.25s) — конкурент взял в первых блоках после apply.
Это позиция, которую мы должны были держать в watchlist постоянно.

Задокументировано ранее: `memory/project_coverage_gap_deepscan_starvation.md`

### Фикс: priority rescan для HF 1.0–1.15

**Идея:** отдельный быстрый проход каждые ~300s только по заёмщикам из DB с расчётным
HF в диапазоне 1.0–1.15 (near-liquidatable tier). Не ждать 7200s deep scan.

**Реализация:**

В `workers/position_refresh_worker.py` (или отдельный `near_liq_scanner`):

```python
# Каждые PRIORITY_SCAN_INTERVAL_SEC = 300 секунд
# SELECT borrower FROM borrowers
#   WHERE hf_estimate BETWEEN 0.95 AND 1.15
#   AND last_seen < now() - 180   -- не сканировали >3 мин
#   ORDER BY hf_estimate ASC      -- самые близкие к ликвидации — первые
#   LIMIT PRIORITY_SCAN_CAP       -- 500-1000
```

Эти заёмщики идут в `hf_batch_worker` → если HF < 1.30 → добавляются в watchlist.

**Почему не ломает архитектуру:** не заменяет deep scan, а дополняет его.
Near-liq tier маленький (реально <5% от 26k = <1300), поэтому LIMIT 500-1000 покрывает всё.

---

## WATCHED_NO_ATTEMPT (12 позиций)

### Данные

| Pair | gross_profit | take | delta_blocks | borrower |
|------|-------------|------|--------------|---------|
| wstETH/LUSD | $0.45–$0.97 | $0.40–$0.92 | 4–16 | `0xfb702e95fa` (×11) |
| WETH/DAI | $0.06 | $0.04 | 12 | `0x52e93a7b59` |
| weETH/WBTC | $0.09 | $0.06 | 4 | `0xb9cafcae82` |

### Корень 1 (wstETH/LUSD ×11): LUSD в SWAP_OOG_SKIP_DEBT_SYMBOLS

```python
# analysis/profit_simulator.py:216-236
# BUG-SWAP-OOG (2026-05-23): LUSD/USDC UniV3 pool — ~450k gas на swap → OOG.
if _debt_sym_check in SWAP_OOG_SKIP_DEBT_SYMBOLS:   # {"LUSD"}
    return {"expected_profit_usd": -999_999.0, "swap_venue": "oog_skip", ...}
```

Decision_worker получает `profit=-999999` → calldata не строится →
`pre_calldata=None` → Gate: `no_calldata`. Один заёмщик `0xfb702e95fa`, ликвидировался
11 раз (CLOSE_FACTOR=0.5, каждый раз 50% долга), итого ~$6 пропущено.

Комментарий в коде: *"Unfixable without contract v19"* — написано при v18 (май 2026).
**v19/v20 сейчас активны.** Актуальность бана под вопросом — нужна проверка.

### Корень 2 (WETH/DAI, weETH/WBTC): требует отдельного исследования

Маршруты в config существуют. Почему нет attempt — нужно смотреть в логах
по конкретным borrower/блок. Микро-позиции ($0.04–$0.06 take).

---

## Приоритизация

| Проблема | Пропущено | Сложность | Приоритет |
|---------|-----------|-----------|-----------|
| Deep scan starvation | $1.44+ при каждом cascade | Средняя | **1** |
| LUSD OOG ban | ~$6 за 11 событий | Малая (проверить v19) | **2** |
| WETH/DAI, weETH/WBTC | $0.04–$0.06 | Диагностика | 3 |

---

## Файлы

- `workers/position_refresh_worker.py` — deep scan (LIMIT 10000, interval 7200s)
- `analysis/profit_simulator.py` — SWAP_OOG_SKIP_DEBT_SYMBOLS (строки 216–236)
- `config.py` — SWAP_OOG_SKIP_DEBT_SYMBOLS, DEBT_TOKENS["LUSD"]
- `memory/project_coverage_gap_deepscan_starvation.md` — контекст deep scan проблемы
