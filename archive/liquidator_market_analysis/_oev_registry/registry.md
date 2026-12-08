# OEV/SVR-реестр — приор по чейнам (Фаза 0)

**Дата:** 2026-06-16 · Источники: Chainlink SVR docs, Aave governance ARFC, Pyth docs, on-chain verify.

> Приор-матрица для фаз 2–6: где «captured» ожидаем — трейс подтверждает; где
> «свободно» — трейс ищет реальный catchable take. Решает всё равно слой C (трейс),
> это лишь предсказание + список EntryPoint'ов для детекта.

---

## 1. Atlas (Chainlink SVR) EntryPoint'ы — per chain

Atlas v1.6.4 = единый контракт-вход аукциона SVR (`metacall` селектор `0x4317ca01`).
Источник: docs.chain.link/data-feeds/svr-feeds/searcher-onboarding-atlas.

| Чейн | Atlas EntryPoint | DappControl | Verify |
|---|---|---|---|
| **Arbitrum** | `0x8ad1aE9D97C79aA68A0a151E83ff3942f68F86C1` | `0xe15BBa987C002ecc3586e81244517877D294d291` | ✅ (= наш Aave-эталон) |
| **Base** | `0x583dcFef0D240DC80753F0F0B26513feE27D9B77` | `0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83` | ✅ on-chain: 24.5 KB кода |
| **BNB** | `0x21B7d28B882772A1Cfe633Daee6f42ebb95DeC4E` | `0x7D50b32444609A9B53BcF208c159C8d0d0767835` | (вне нашей карты) |
| **Optimism** | — **НЕ задеплоен** | — | ❌ Atlas/SVR на OP нет |
| Ethereum | (SVR через Flashbots/Titan MEV-Share, не Atlas) | — | вне карты (B5 skip) |

- Bid endpoint: `https://svr-bid-endpoint.chain.link/` · WS `wss://svr-bid-endpoint.chain.link/ws/solver`.
- Сверка терминологии: в нашем `ATLAS_ARCHITECTURE.md` адрес `0xe15bba987c…` назван
  «шаблон Execution Environment» — по докам это **DappControl**. Учесть при декоде.

## 2. Chainlink SVR feed-покрытие (Aave assets)

Aave v3 перевёл на SVR-фиды (governance ARFC, snapshot 2026-03-17, AIP 2026-03-23,
**approved конец марта 2026**):

- **Base Aave:** WETH, wstETH, weETH, cbETH, wrsETH, ezETH, cbBTC, tBTC, lBTC, USDC, syrupUSDC, AAVE (+USDbC, EUR).
- **Arbitrum Aave:** ETH, wstETH, weETH, rsETH, ezETH, rETH, WBTC, tBTC, USDCn, USDT0, AAVE, LINK (+DAI, USDC, LUSD, FRAX, ARB).

⇒ SVR-фиды для **всех мажорных активов** на Base и Arb СУЩЕСТВУЮТ. Это те же активы,
что используют Morpho/Compound. НО наличие SVR-фида ≠ что конкретный рынок на него
указывает (Morpho-маркеты выбирают оракул сами) — это per-market вопрос (слой C).

## 3. Альт-OEV: Pyth Express Relay (ВТОРОЙ канал рекаптура)

Pyth Express Relay — независимая OEV-система (priority-аукцион, контракт собирает
бид и шлёт долю протоколу). Live на ~11 EVM-чейнах (вкл. Base/Arb/OP/Ethereum).
**Morpho + Re7 Labs + Pyth интеграция есть на Base** (Re7 выбрал Pyth для своих
Morpho-вольтов). ⇒ Часть Base Morpho ликвидаций может рекаптуриться **через Pyth
ER, а не Atlas**.

- Адрес Express Relay-контракта из доков не вытащен → **резолвим эмпирически** из
  данных Morpho Base (Фаза 4): кластеризуем `tx.to` ликвидаций, ищем повторяющийся
  aggregator-EntryPoint с бид-потоком. Это наш надёжный метод (адрес из живого
  on-chain якоря, не из константы).
- **Детект в слое C должен покрывать ОБА канала:** Atlas (адреса §1) + Pyth ER
  (резолв) + любой прочий EntryPoint, а не только Atlas.

---

## 4. Приор-матрица (вход в фазы 2–6)

| Рынок | SVR-фид есть? | Atlas на чейне? | Pyth ER? | **Приор рекаптура** | Фаза |
|---|---|---|---|---|---|
| Aave Arbitrum | ✅ (изм.) | ✅ | — | **~99% captured (ИЗМЕРЕНО)** | эталон |
| **Arb Morpho** | ✅ фиды есть | ✅ | возможно | ❓ per-market — **трейс** | 2 |
| **Arb Compound** | ✅ фиды есть | ✅ | — | ❓ — **трейс** | 3 |
| **Base Morpho** 🎯 | ✅ фиды есть | ✅ `0x583d…` | ✅ (Re7) | ❓ **make-or-break — трейс** (два канала!) | 4 |
| **Base Aave** | ✅ approved мар-2026 | ✅ `0x583d…` | — | **вероятно ~captured** (как Arb Aave) | 5 |
| **Base Compound** | ✅ фиды есть | ✅ `0x583d…` | возможно | ❓ — **трейс** | 6 |
| **Optimism Aave** | ❌ нет SVR/Atlas | ❌ | возможно | **вероятно НЕ captured** (бонус у ликвидаторов) | 6 |

**Ключевые выводы Фазы 0:**
1. **Optimism структурно свободен от SVR** (Atlas не задеплоен) — единственный наш
   целевой чейн без Chainlink-рекаптура. Но поток мелкий ($712k/90д). Pyth ER на OP
   проверить эмпирически (низкий приор).
2. **Base & Arbitrum Aave — сильный приор «занято»** (SVR-фиды на все мажор-активы
   approved конец марта 2026). Base Aave почти наверняка повторит Arb Aave (~3% маржа).
3. **Morpho/Compound — НЕ решается реестром.** SVR-фиды существуют, но указывает ли
   рынок на SVR-вариант — per-market. + Base Morpho имеет ВТОРОЙ канал (Pyth ER).
   Поэтому Base Morpho ($92.5M, 94% тезиса) — обязательный эмпирический трейс с
   детектом обоих каналов.

## 5. Источники
- Atlas onboarding (адреса) — https://docs.chain.link/data-feeds/svr-feeds/searcher-onboarding-atlas
- SVR feeds — https://docs.chain.link/data-feeds/svr-feeds
- Aave SVR multi-network ARFC (Base/Arb assets) — https://governance.aave.com/t/arfc-aave-chainlink-svr-multi-network-expansion-base-arbitrum/24241
- Pyth Express Relay — https://docs.pyth.network/express-relay/how-express-relay-works
- Re7+Pyth на Base Morpho — https://www.pyth.network/blog/re7-labs-selects-pyth-to-power-morpho-lending-vaults
- on-chain verify Base Atlas (eth_getCode, 24.5 KB) — Alchemy Base, 2026-06-16
