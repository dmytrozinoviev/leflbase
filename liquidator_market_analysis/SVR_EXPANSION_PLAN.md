# SVR / OEV-расширение — план ресёрча (перед разработкой)

**Дата:** 2026-06-16 · **Статус:** план, разработки стратегий ещё нет.

> **Зачем.** `strategy_expansion/` измерил по каждому рынку **gross-поток** ликвидаций
> (count / размеры / концентрация ботов). Но ни один рынок не проверен на
> **OEV-рекаптур (SVR)** — а именно он на Aave Arbitrum превратил «$222k Atlas» в
> реальные ~$6.4k ликвидаторам (3%). То есть gross-числа `strategy_expansion`
> (включая Base Morpho **$92.5M/90д**) — это та же метрика, что обманула нас на
> Aave в 15–35×. **До любой разработки** надо узнать долю рекаптура на целевых
> рынках тем же методом, что мы применили к Aave (`arbitrum/aave_v3/`).

## Что закрываем

Для каждого рынка из `strategy_expansion`:
```
catchable take ≈ gross × (1 − OEV_recapture) × наш_реалистичный_win_share
```
- `gross` — есть (`strategy_expansion/.../*_liq.json` + FINDINGS).
- `win_share` — прокси есть (концентрация ботов: top1/top5).
- **`OEV_recapture` — НЕ измерено. Это и есть предмет этого плана.**

Если `OEV_recapture` высок (как Aave: ~99%) — gross-поток рынка нам недоступен,
он рекаптурится протоколом/Chainlink, и строить под него инфру нет смысла.

## Мост к существующим артефактам

- **Вход** (tx-листы + gross) уже собран `strategy_expansion`: `morpho_liq.json`,
  `base/morpho/morpho_base_liq.json`, `compound`-absorb и т.д.
- **Метод** (трейс → net + декод бида) уже есть: `arbitrum/aave_v3/scripts/`.
- SVR-ресёрч = **прогнать метод над уже собранными tx-листами**. Всё read-only,
  Alchemy Arb/Base поддерживают `prestateTracer` → сервер у секвенсера НЕ нужен
  (он только для боевого исполнения). Эту работу можно сделать ПОЛНОСТЬЮ до любой
  инвестиции в Base-инфру — это и есть правильный гейт.

## Как определять SVR-статус (3 слоя)

| Слой | Что меряем | Стоимость | Роль |
|---|---|---|---|
| **A. Реестр** | SVR-фиды Chainlink на чейне + адреса Atlas EntryPoint (Base/OP) | дёшево | приор по всем рынкам сразу |
| **B. Привязка** | указывает ли оракул рынка на SVR-вариант фида (on-chain конфиг) | средне | предсказывает |
| **C. Трейс** | по реальным ликвидациям: % через OEV-EntryPoint / `SolverTxResult.bidAmount` / net-ratio take vs gross | дорого (per-tx) | **РЕШАЮЩИЙ** |

Слой C диспозитивен: если ликвидация физически идёт через OEV-EntryPoint и платит
бид — она captured, независимо от деталей оракула. Первый сигнал прост: **direct
`liquidationCall` от простого бота (НЕ captured) vs роутинг через aggregator-
EntryPoint с бидом (captured).** Расширить детект EntryPoint'ов за пределы Atlas
(Pyth Express Relay, Redstone OEV и пр.) — не только `0x8ad1ae9d`.

## Приоры по чейнам

SVR live на: **Arbitrum, Base, BNB, Ethereum, HyperEVM** (источник: `arbitrum/aave_v3/ATLAS_ARCHITECTURE.md`). **Optimism — НЕ в списке.**

**Фаза 0 уточнила (`_oev_registry/registry.md`):** Atlas EntryPoint — Arb `0x8ad1aE9D…86C1`, **Base `0x583dcFef0D…9B77`** (verify: 24.5 KB кода), BNB `0x21B7d28B…`; **на Optimism Atlas НЕ задеплоен** (структурно вне SVR). Aave SVR-фиды на Base/Arb approved конец марта 2026 (все мажор-активы). ⚠️ **Второй канал рекаптура — Pyth Express Relay** (Re7 использует его на Base Morpho) → детект слоя C должен покрывать ОБА (Atlas + Pyth ER).

| Рынок | Приор | Комментарий |
|---|---|---|
| Aave Arbitrum | captured ✅ измерено | ~99% бид → протокол, ~3% солверу |
| **Base Aave** | вероятно captured | тот же протокол + SVR на чейне |
| **Base Morpho** 🎯 | **неизвестно — make-or-break** | permissionless-маркеты, оракул per-market → SVR не автоматический. Несёт ~94% тезиса Base |
| Arb Morpho / Compound | проверить | SVR на чейне есть; дёшево (тулкит на Arb) |
| Optimism Aave | вероятно НЕ captured | SVR на OP не заявлен; но поток мелкий |

## Последовательный план (утверждён 2026-06-16)

Сиквенс слоя C: **сначала Arbitrum (де-риск метода на дешёвой готовой инфре),
потом Base Morpho (главный приз).**

| Фаза | Что | Папка | Усилие | Статус |
|---|---|---|---|---|
| **0** | Реконка реестра (слой A): SVR-фиды Chainlink + Atlas EntryPoint на Arb/Base/OP → матрица-приор по всем рынкам | `_oev_registry/` | ~½ дня | ✅ `_oev_registry/registry.md` (2026-06-16) |
| **1** | Обобщить тулкит: вход = JSON-лист из `strategy_expansion` (вместо dashboard.db); конфиг EntryPoint/денилист/чейн в шапке. Регресс на Aave Arb (ждём ~3%) | `arbitrum/aave_v3/` (рефактор) | ~1 дн | ⬜ |
| **2** | Слой C+L2: **Arbitrum Morpho** | `arbitrum/morpho_blue/` | ~1 дн | ✅ **0% SVR, 100% DIRECT**; net-трейс: пирог ≈**$29k net/90д на всех** (net≈gross, рекаптуры нет; не $1.03M — сжат LLTV). Пилот для Base. `morpho_blue/FINDINGS.md` |
| **3** | Слой C+L2: **Arbitrum Compound** | `arbitrum/compound_v3/` | ~1 дн | ✅ **частичный SVR (43% tx / 14% $)**, big money DIRECT; net-трейс профит **$33k (52%=1 кит $428k)**. 🟡 `compound_v3/FINDINGS.md` |
| **4** | Слой C: **Base Morpho** 🎯 — решает судьбу Base-плана (вход `strategy_expansion/base/morpho/morpho_base_liq.json`) | `base/morpho_blue/` | ~1–2 дн | ⬜ |
| **5** | Слой C: **Base Aave** (вход `strategy_expansion/base/aave/aave_base_liq.json`) | `base/aave_v3/` | ~1 дн | ⬜ |
| **6** | Слой C: **Base Compound** + **Optimism Aave** (по убыванию ставки) | `base/compound_v3/`, `optimism/aave_v3/` | ~1 дн | ⬜ |

Каждая фаза 2–6 даёт `FINDINGS.md`: доля OEV_recapture, реальный catchable take,
go/no-go. Решение «строить ли Base-инстанс» принимается ПОСЛЕ фазы 4.

📊 **Сводные сравнительные таблицы по сети** ведём в `<сеть>/COMPARISON.md`
(напр. `arbitrum/COMPARISON.md` — Aave ↔ Morpho ↔ Compound в одном окне).

## Что переиспользуем / адаптируем из `arbitrum/aave_v3/scripts/`

| Скрипт | Переиспользование |
|---|---|
| `build_aave_reserves.py` | → денилист контрактов протокола; для Morpho/Compound свой список «контрактов-кастодиантов» |
| `atlas_net_trace.py` | конфиг в шапке (`DEC/STABLE/BAND/WETH/POOL/EntryPoint/RPC`) + источник tx-листа → JSON `strategy_expansion` |
| `atlas_bid_scan.py` | `SolverTxResult`-сигнатура та же; EntryPoint-адрес меняется per-chain; добавить альт-EntryPoint'ы (Pyth ER) |
| `atlas_cost_scan.py` | без изменений (по кэшу) |

## Ключевые уроки метода (не повторять ошибки Aave)

1. **net-ratio 1.0 ≠ бенефициар** — в OEV это может быть казна-получатель бида.
   Всегда сверять с явным `bidAmount` из событий аукциона (`BID_SINKS`).
2. Записанный `liquidator` ≠ бенефициар — профит часто на отдельном адресе.
3. prestateTracer пинить на Alchemy (Arb/Base).
4. Полноту EntryPoint'ов проверять — не только Atlas (Pyth Express Relay и пр.).
5. **«Поток» (repaid/объём долга) ≠ профит.** Бонус = `repaid × (LIF−1)`, LIF зависит
   от LLTV рынка. На Morpho Arb $1.03M «потока» → пирог-бонус всего ~$29k (высокий
   LLTV). **ОБЯЗАТЕЛЬНО** считать бонус через LLTV-микс на КАЖДОМ рынке, иначе объём
   обманет (как Base Morpho $92.5M может оказаться мелким пирогом).
6. **Count ≠ value.** Доминирующий по числу tx бот может фармить пыль (само-ликвидации)
   и забирать ~0 денег — мерить концентрацию по $, не по count.

## Источники
- `arbitrum/aave_v3/FINDINGS.md`, `ATLAS_ARCHITECTURE.md` — метод и эталон Aave.
- `../strategy_expansion/README.md` — gross-карта рынков (входы).
- Chainlink SVR — https://docs.chain.link/data-feeds/svr-feeds
