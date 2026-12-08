---
name: project-le-base-fluid-pools-wrong-addresses
description: "le-base: три адреса Fluid-пулов в hot path остались арбитрумовскими и на Base указывают на ДРУГИЕ пары — найден при ревью Phase 7 (2026-08-12), ИСПРАВЛЕНО тем же днём (Fluid venue отключён) — см. [[project-le-base-phase7-review-fixes-2026-08-12]]"
metadata: 
  node_type: memory
  type: project
  originSessionId: 8d4a62c6-259f-486e-a0f0-f70dc2061245
  modified: 2026-08-12T09:25:44.386Z
---

**✅ ИСПРАВЛЕНО 2026-08-12, тем же днём** — см.
[[project-le-base-phase7-review-fixes-2026-08-12]]. Fluid venue отключён целиком
(дикты/ветки удалены, не просто опустошены), не починен — эта находка больше не
блокер. Остальное ниже — исходная находка, оставлена как контекст.

2026-08-12 (ревью Phase 7, [[project-le-base-phase7-contract-2026-08-12]]): три адреса
Fluid-пулов в `workers/dex_liquidity_worker.py` (`_FLUID_LST_POOLS`) и
`workers/decision_worker.py` (`_FLUID_POOL_BY_SYMBOL`) — байт-в-байт арбитрумовские из v3.
На Base по этим адресам ЕСТЬ код (Fluid деплоит детерминированно), но это другие пары,
поэтому ни один автотест и ни одна проверка «контракт существует» этого не ловит.

Проверено on-chain через Fluid resolver `0x05Bd8269A20C472b148246De20E6852091BF16Ff`
(`getAllPoolAddresses()` → 18 пулов на Base):

| символ в коде | адрес в коде | что это на самом деле на Base | правильный Base-адрес | availETH |
|---|---|---|---|---|
| weETH  | `0x667701e5…` | **wstETH/ETH** | `0x3c0441b42195f4ad6aa9a0978e06096ea616cda7` | 0.07 |
| wstETH | `0x0b1a513e…` | **sUSDS/wstETH** | `0x667701e51b4d1ca244f17c78f7ab8744b4c99f9b` | 29.70 |
| ezETH  | `0xc8f989e9…` | **USDai/USDC** | `0x5d538ae12f9539ac457cd5fdbdec02d5779f0971` | 7.10 |

**Why:** venue `fluid`/`split` выбираются в `profit_simulator` по ёмкости, прочитанной из
чужих пулов (для weETH завышена в ~420×), и гарантированно реверят on-chain: контракт
делает `approve(fluidPool, collateral)` + `swapIn(swap0to1=true)`, но token0 чужого пула —
другой токен; для «ezETH» token1 = USDC, а контракт ждёт native ETH → `ethReceived == 0` →
`revert "FL: fluid liq: zero ETH"`. Корень — Phase 5 (§5.4/5.6), но коммит Phase 7 внёс в
`FlashLiquidator.sol` комментарий «Fluid is Base-native, was never Camelot/Arbitrum-specific»,
который закрывает этот вопрос как решённый — из-за него баг легко проскочит дальше.

**How to apply:** экономически Fluid на Base почти пуст (0.07 / 29.7 / 7.1 ETH) против
Aerodrome (wstETH $2.87M, weETH $599k) — правильное решение не чинить адреса, а **отключить
fluid/split venue на Base** (пустой `_FLUID_POOL_BY_SYMBOL` + убрать Fluid из
`_fluid_max`/`fire_swap_capacity_usd`), оставив Aerodrome единственным LST-venue. Если
Fluid всё же понадобится — брать адреса ТОЛЬКО из `getAllPoolAddresses()` резолвера и
проверять token0/token1, а не переносить из v3. Правило шире: любой адрес, унаследованный
от v3, надо валидировать по СОДЕРЖИМОМУ (token0/token1/symbol), а не по наличию кода —
см. [[feedback-oev-relay-forensics-method]].
