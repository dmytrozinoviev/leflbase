---
name: feedback-slot0-shape-differs-univ3-slipstream
description: "slot0() у Uniswap V3 — 7 значений, у Aerodrome SlipStream — 6; ABI-биндинг на одну форму ломает вторую"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: ff8aa3eb-6278-4a84-a718-36ea0e6b4c4c
  modified: 2026-08-21T17:09:31.177Z
---

**`slot0()` у Uniswap V3 возвращает 7 значений (…, `feeProtocol`, `unlocked`), у Aerodrome
SlipStream — 6 (без `feeProtocol`).** Биндинг через ABI на одну форму даёт
`BadFunctionCallOutput` на каждом вызове для другой. В le-base читаем `slot0` сырым
`eth_call` и берём первое слово — `sqrtPriceX96` первый в обеих формах
(`workers.price_worker._slot0_sqrt_price_x96`).

**Why:** поймано живой проверкой перед деплоем P2 (2026-08-21) и потом второй раз на самом
проде — в `main.bootstrap_prices` лежала СВОЯ копия того же чтения. Цена cbADA/cbDOGE
(их пулы — SlipStream) не приходила бы никогда, а в логе был бы только счётчик отказов:
источник цены единственный, Chainlink-фида у этих активов на Base нет.

**How to apply:**
- Любой новый пул в `DEX_SPOT_PRICE_FEEDS` / venue-таблицах проверять ЖИВЫМ чтением до
  деплоя, а не только юнит-тестом на математике: форма ответа — свойство venue, а не наша.
- Не заводить второй копии формулы цены рядом с воркером. Дубликат в `bootstrap_prices`
  разъехался с воркером сразу по двум осям (форма slot0 и незнание `quote_symbol`) в один
  день. Бутстрап теперь зовёт функции воркера.
- В ABI-константах для таких пулов держать только `liquidity()` — описание `slot0` там
  приглашает повторить ошибку.
