# Base — DEX venue вместо Camelot: реальные данные по ликвидности (2026-08-11)

> **Зачем этот документ.** Phase 6 (`liquidation_engine_base/docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md`,
> §6.1) требовал research (не угадывание) для замены Camelot — DEX-venue, на
> который движок свопает collateral → repay-asset при ликвидации. Третья и
> последняя независимая ветка Phase 6 research (после (a)
> [[project-le-base-phase6-flashblocks-oev-research-2026-08-11]] и (b)
> [[project-le-base-phase6-public-mempool-hypothesis-2026-08-11]]). Метод:
> реальные ончейн-данные по ликвидности через dexpaprika (не общий TVL
> дэшборда) на конкретных парах текущего `COLLATERAL_WHITELIST`/
> `UNISWAP_FEE_TIERS`, плюс архитектурное исследование интерфейсов
> кандидатов. Research-сессия, без изменений в коде/конфиге/Solidity.

---

## Итог одной строкой

**Aerodrome (конкретно продукт SlipStream, не базовый ve(3,3)-AMM) —
однозначный кандидат**, и что критично: SlipStream — это **форк Uniswap V3
с сохранённым интерфейсом**, включая callback'и — интеграция дешевле, чем
предполагал исходный план ("новый Solidity-код роутинга"). По 7 из 13
проверенных whitelist-активов Aerodrome держит **в 5-∞ раз больше реальной
ликвидности**, чем сейчас используемый Uniswap V3 (LBTC вообще не
свопаем без Aerodrome — контракт сегодня не может его ликвидировать).
PancakeSwap V3 (тоже форк Uniswap V3, тот же интерфейс) неожиданно всплыл
как значимый третий источник ликвидности для SOL/cbXRP — стоит держать в
уме, не обязательно интегрировать сразу.

---

## 1. Метод

Для каждого актива из `config.py` `COLLATERAL_WHITELIST`/
`MORPHO_COLLATERAL`-дополнений — `getTokenPools` (dexpaprika), сортировка
по `liquidity_usd`, топ-10 пулов, любой DEX на Base (не только Uniswap/
Aerodrome). Сравнение с текущими цифрами в `UNISWAP_FEE_TIERS`/
`MULTI_HOP_PATHS` (записаны в Phase 5, 2026-08-05, тот же источник данных
что и сейчас — прямое сравнение корректно, не apples-to-oranges).
13 активов проверено; USDbC/wrsETH/EURC/WETH/USDC/GHO не проверялись
отдельно — либо legacy-collateral с LTV=0 (USDbC), либо FROZEN-резерв
(wrsETH), либо уже заведомо глубокие базовые пары (WETH/USDC), либо
priced flat (GHO/EURC — не через DEX-ликвидность вовсе).

---

## 2. Ликвидность по активам: Uniswap V3 (текущий venue) vs альтернативы

| Актив | Текущий Uniswap V3 route | Aerodrome SlipStream | Другое | Множитель | Приоритет |
|---|---|---|---|---|---|
| **LBTC** | **$0** (нет реального пула, поэтому в `UNISWAP_FEE_TIERS` нет записи — контракт сегодня не может ликвидировать LBTC) | **$3.46M** (LBTC/cbBTC) | PancakeSwap $11.3k, UniV4 $9.5k (оба дуст) | **∞** | 🔴 КРИТИЧНО |
| **tBTC** | $24.3k (route через cbBTC, `MULTI_HOP_PATHS`) | **$921k** суммарно (tBTC/USDC $326k + tBTC/cbBTC $213k+$180k + tBTC/WETH $202k+$13k) | PancakeSwap tBTC/cbBTC $53.9k | **~38x** | 🔴 ВЫСОКИЙ |
| **cbETH** | $34.9k (cbETH/WETH, fee=500) | **$4.46M** (cbETH/WETH SlipStream) | — | **~128x** | 🔴 ВЫСОКИЙ |
| **wstETH** | $102.3k (wstETH/WETH, fee=100) | **$2.87M** (wstETH/WETH SlipStream) | — | **~28x** | 🔴 ВЫСОКИЙ |
| **SOL** | $39.5k (SOL/USDC) | $423.1k (SOL/USDC) + $344.8k (SOL/cbBTC) + $58.0k (SOL/WETH) ≈ **$826k** | **PancakeSwap ≈$1.9M** суммарно (SOL/? $793k + SOL/cbBTC $602k + SOL/USDC $253k+$21k + SOL/WETH $242k + SOL/cbBTC $12k) | **~48x** (Aero+Pancake combined) | 🔴 ВЫСОКИЙ |
| **weETH** | $28.0k (weETH/WETH, fee=100) | **$599.1k** (weETH/WETH SlipStream) | — | **~21x** | 🟡 СРЕДНИЙ-ВЫСОКИЙ |
| **cbXRP** | $40.1k (cbXRP/USDC) | $328.9k (cbXRP/WETH) + $178.9k (cbXRP/cbBTC) + $132.3k (cbXRP/WETH, старый пул) ≈ **$640k** | **PancakeSwap $511.6k** (cbXRP/? неизв. токен) + $67.0k (cbXRP/WETH) ≈ $579k | **~16x** (Aero+Pancake combined) | 🟡 СРЕДНИЙ-ВЫСОКИЙ |
| **AAVE** | $195.8k (AAVE/WETH) / $22.1k (AAVE/USDC) | **$953.7k** (AAVE/WETH SlipStream) | PancakeSwap $25.7k | **~4.9x** | 🟢 СРЕДНИЙ |
| **cbBTC** | $8.4-11M (уже глубоко, оба варианта WETH/USDC) | $8.7-18.8M (несколько глубже) | PancakeSwap $4.85M | **~1.3-1.7x** | ⚪ низкий (уже достаточно) |
| **USDe** | $1.0M | $1.0M (почти идентично) | — | **~1x** | ⚪ низкий (уже достаточно) |
| **ezETH** | $5.1k (дуст) | $5.6k (дуст) | — | **~1x** | ⚪ низкий (мёртвый резерв, LT=0.001, не важно) |

**Вывод из таблицы:** это не "немного лучше" — для 5 из 13 активов
(LBTC/cbETH/wstETH/tBTC/SOL) Uniswap V3 либо не имеет рабочего маршрута
вообще, либо использует пул на 1-2 порядка мельче, чем реально доступно на
рынке. Каждая такая ликвидация сегодня либо технически невозможна (LBTC),
либо съедает избыточный slippage относительно любого конкурента, который
умеет маршрутизировать через Aerodrome.

---

## 3. Архитектура: Aerodrome SlipStream — форк Uniswap V3, не новый протокол

**Ключевая находка** (несколько независимых источников, включая
официальный `github.com/aerodrome-finance/slipstream`): SlipStream — это
**форк контрактов Uniswap V3** (сделан изначально Velodrome, портирован на
Aerodrome в 2024). Прямая цитата: "Aerodrome has **preserved the
UniswapV3 interface (including callbacks)** to make integration with the
pools easier." Это архитектурно другой продукт, чем "базовый" Aerodrome
(ve(3,3)-стиль AMM, `dex_id: aerodrome` в данных выше, не `aerodrome_v3`/
`aerodrome_slipstream_3`) — тот использует V2-подобный `Router.sol` с
`Route[]`-структурами (`swapExactTokensForTokens`), интерфейс
действительно другой. **Но именно базовый AMM почти не участвует в
ликвидности наших пар** (см. таблицу §2 — везде, где Aerodrome даёт
значимую цифру, это `aerodrome_v3`/`aerodrome_slipstream_3`, т.е.
SlipStream) — интеграция V2-стиля роутера, скорее всего, не нужна вовсе.

**Верифицированные адреса Base mainnet (BaseScan, 2026-08-11):**
- SlipStream Swap Router: `0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5`
- SlipStream Pool Factory: `0xeC8E5342B19977B4eF8892e02D8DAEcfa1315831`
- SlipStream Quoter (QuoterV2-style): `0x254cf9e1e6e233aa1ac962cb9b05b2cfeaae15b0`
- (Базовый ve(3,3) Router, вероятно НЕ понадобится): `0xcf77a3ba9a5ca399b7c97c74d54e5b1beb874e43`

**Практическое следствие для стоимости интеграции**, вопреки исходной
формулировке плана ("если выбор падёт на Aerodrome, это новый Solidity-код
роутинга, не смена константы адреса"): раз calldata-интерфейс
(`exactInputSingle`/`exactInput`, callback-паттерн) идентичен Uniswap V3,
основная часть текущего `analysis/calldata_encoder.py`
(UniV3 path-encoding helper, см. `# ── UniV3 path encoding helper` —
comment на строке ~747) **переиспользуется почти без изменений** — меняется
только адрес роутера/фабрики на конкретный своп, не формат calldata. Это
дешевле, чем была интеграция Camelot на Arbitrum (Camelot = Algebra-пулы,
реально другой интерфейс, потребовавший отдельных `liquidateCamelot*`
Solidity-функций — см. `contracts/src/FlashLiquidator*.sol`). Разумная
модель по аналогии с уже существующим паттерном контракта (Camelot как
"вторичный venue" на Arbitrum): **Aerodrome SlipStream как второй
роутер-адрес, выбираемый per-swap** (venue-флаг уже существует в текущем
пайплайне для Camelot/Fluid split — `profit_simulator`/`swap_venue`,
см. `core/adapters/base.py:183`), не полная замена Uniswap V3.

**PancakeSwap V3** — тоже подтверждённый форк Uniswap V3 (по индустрии
известно; отличие только в стандартных fee-tier'ах: Pancake 0.25%/50-tick
vs Uniswap 0.3%/60-tick — не архитектурное отличие, только параметр).
Всплыл в данных §2 как значимый источник **именно для SOL/cbXRP**, не был
в исходном списке кандидатов плана (§6.1 упоминал "возможно BaseSwap/
SushiSwap как второстепенные"). Тот же низкий интеграционный барьер, что и
у Aerodrome SlipStream (тот же UniV3-совместимый интерфейс) — если решение
по SOL/cbXRP потребует третий venue, добавление дешёвое, но **не
приоритет этой сессии** (Aerodrome одного покрывает 5 из 5 критичных
активов; Pancake добавляет глубину только для 2 активов, где Aerodrome уже
даёт кратный выигрыш).

---

## 4. Рекомендация

1. **Добавить Aerodrome SlipStream как второй swap-venue** (не замена
   Uniswap V3 — тот остаётся основным для пар, где уже глубок: WETH/USDC,
   cbBTC/USDC, cbBTC/WETH, USDe/USDC). Архитектурно — второй
   router/factory адрес, выбираемый per-swap через существующий venue-flag
   паттерн, не новый ABI/новые Solidity-функции (в отличие от Camelot).
2. **Обязательно для LBTC** — без этого актив физически неликвидируем на
   Base сегодня (нулевая реальная ликвидность на Uniswap V3, только
   комментарий-заглушка в `UNISWAP_FEE_TIERS`). Закрывает open item из
   §5.7 плана ("Aave-path эквивалент phantom-3000-гейта — реальный риск
   для LBTC").
3. **Высокий приоритет: cbETH, wstETH, tBTC** — не были ранее отмечены как
   проблемные в Phase 5 (записи в `UNISWAP_FEE_TIERS` есть и "работают"),
   но реальный множитель ликвидности (28-128x) означает, что сегодняшние
   маршруты для этих активов исполняются на пулах-каплях относительно
   рынка — прямой риск слипеджа/частичного исполнения при реальном размере
   сделки, тихо режущий профит на каждой такой ликвидации.
4. **Средний приоритет: weETH, AAVE, cbXRP, SOL** — уже отмечены как
   "тонко" в комментариях Phase 5 (`plan §6.1`), это исследование даёт
   точные цифры вместо оценки "$644k"/"$700k+"/"$500k+" на глаз.
5. **cbBTC/USDe/ezETH — без изменений**, Uniswap V3 уже достаточно глубок
   (или актив мёртв — ezETH).
6. **PancakeSwap V3 — не сейчас**, задокументировать как известный резерв
   глубины для SOL/cbXRP на случай, если Aerodrome-путь для них тоже
   окажется недостаточным на практике.

**Важно — это НЕ решение поменять что-либо в коде.** Это research-вывод
для implementation-сессии Phase 6/7: конкретные адреса
(§3) и приоритеты (§4) готовы к использованию, когда придёт время писать
Solidity/обновлять `config.py`. Изменение calldata/деплой контракта — вне
объёма research-сессии, требует отдельного явного подтверждения
пользователя перед тратой газа (правило Phase 7 плана).

---

## 5. Как применять

Закрывает **последний из трёх research-пунктов Phase 6** (§6.1 плана).
Все три ветки (a/b/c) теперь закрыты — следующий шаг: **implementation-
сессия Phase 6** (полный редизайн execution/broadcast, §6.2 плана), которая
теперь может опираться на все три вывода:
(a) Kairos/Timeboost переносить некуда (нет инфраструктуры);
(b) `svr_bundle_detector.py` менять почти не нужно (гипотеза "мемпул
публичный" опровергнута);
(c) Aerodrome SlipStream — второй swap-venue, дешёвая интеграция (тот же
UniV3-интерфейс), критично для LBTC и ещё 4 активов.
Контрактная часть (Phase 7) может начинаться сразу за implementation-
сессией Phase 6, используя адреса из §3 этого документа.
