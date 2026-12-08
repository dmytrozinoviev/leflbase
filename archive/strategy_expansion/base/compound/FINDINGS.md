# Compound V3 BASE: вердикт

> **Дата:** 2026-06-16 | **Метод:** прямой on-chain (Alchemy Base), topic-only `AbsorbDebt` `0x1547a878…` (auto-discovery всех Comet'ов). **Скрипт:** `scan_absorb_base.py`. **Данные:** `compound_base_absorb.json`. TVL $21.5M.

## ВЕРДИКТ: 🟡 CONDITIONAL — bonus-поток, контракт ГОТОВ (OP=6/13), add-on к Base-серверу

Compound V3 Base ≈ Arbitrum Compound по масштабу ($10M/год, эпизодично). Прибыльная нога атомарна (absorb+buyCollateral) — наш контракт умеет (OP=6/13), как на Arbitrum. Добавляется на Base-сервер почти готовым.

## Факты (~400д)

- **2,331 absorbs · $10.08M absorbed.** 111 событий ≥$1000 несут $10.06M (остальное пыль, медиана $0). 23 тикета >$100k (max $768k cAERO), 34 шт $10k–100k.
- **Рынки:** cUSDCv3 $8.69M (1573) · cAEROv3 $1.38M (41, Base-native) · cUSDbCv3 $9k (708 — пыль, bridged-USDC сворачивается) · cWETHv3 ~$0.

### Объём по периодам

| Период | Absorbs | USD | Absorbers | top1/top5 |
|---|---|---|---|---|
| 365д | 2,073 | $9.34M | 102 | 11%/48% |
| 180д | 1,668 | $4.33M | 57 | 21%/73% |
| 90д | 649 | **$387k** | 24 | 36%/98% |
| 30д | — | $385k | — | — |

### Эпизодичность

120-150д **$3.94M**, 240-270д **$3.52M**, 300-330д $853k, 360д $739k; recent 30д $385k. Деньги в волнах, как везде.

## Конкуренция

Годовая фрагментирована (top1=11%, 102 absorber'а), recent 90д концентрирована (top5=98%, 24 absorber'а). Похоже на Arbitrum Compound — выигрываемо в волны.

## Вывод

Bonus-поток уровня Aave Base, **контракт готов** (Compound v3 absorb+buyCollateral OP=6/13 — тот же, что на Arbitrum). Add-on к Base-серверу после Morpho/Aave. Не драйвер, но дешёвое расширение (нет нового контракт-кода, в отличие от Moonwell v2).

## Сравнение Base bonus-протоколов (recent 90д)

| | 90д поток | Контракт | Приоритет |
|---|---|---|---|
| Morpho | $92.5M | OP=8 ✅ | 🟢 драйвер |
| Aave | $4.24M | родной ✅ | 🟡 add-on #1 |
| Compound | $387k | OP=6/13 ✅ | 🟡 add-on #2 |
| Moonwell | $811k | ❌ нужен v2 | отложить |
| Euler | $101k | OP=7, но монополия | не включать |
