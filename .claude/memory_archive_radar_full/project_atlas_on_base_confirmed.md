---
name: project-atlas-on-base-confirmed
description: На Base Morpho ВСЕ Chainlink USD-фиды периметра — SVR DualAggregator; цена применяется только при разлоке Atlas или через ~12с cutoff. Atlas отдаёт 91.3% премии бидом
metadata:
  type: project
---

**2026-09-01, подтверждено ончейн.** `0x583dcfef0d240dc80753f0f0b26513fee27d9b77` на Base —
это **Atlas** (`name()="Atlas ETH"`, вход `metacall` `0x4317ca01`). Солвер
`0xd12810b19b596347a3afac206d3ca65d08594b3f` — тот же, что в `ATLAS.md` для Arbitrum.

🔴 **ПОПРАВКА к первому выводу того же дня.** Сначала я записал «на Base нет SVR-unlock,
гонка честная». **Это неверно**, опровергнуто замерами:

- `typeAndVersion()` по всем `CHAINLINK_FEEDS`: **все 8 резолвящихся USD-фидов периметра —
  `DualAggregator 1.0.0`** (cbXRP, cbADA, cbDOGE, cbBTC, tBTC, WETH, SOL, AAVE). Остальные 8
  ревертят — это capped/composite-адаптеры, которые и так не стримят AnswerUpdated.
- `SecondaryRoundIdUpdated` внутри транзакции: **14 из 14** Atlas-tx той ночи, **0 из 18** чужих.
- Решающий тест на оракуле рынка cbXRP/USDC (`0x031b2efC…` → фид `0x9f0c1dd7…`):
  • **кейс A** — transmit есть, разлока нет → цена оракула НЕ меняется, применяется только
    через **6 блоков ≈ 12 с** (cutoff);
  • **кейс B** — transmit в блоке N, `SecondaryRoundIdUpdated` в N+1 → цена меняется **ровно
    в N+1**, в блоке разлока.

То есть механика **та же, что на Arbitrum** ([[project-proliv-2026-08-30-atlas-unlock-confirmed]]):
Atlas платит бид, разлочивает цену и ликвидирует **атомарно в одной транзакции**. До этого
момента новой цены для нас не существует ни на `latest`, ни на `pending`.

**Экономика (43 ликвидации, 14 tx, ночь 30/31.08), посчитана из `SolverTxResult`:**

| | |
|---|---|
| премия (seized − repaid по оракулу в блоке) | **$4 814.53** |
| − бид на dAppControl `0xa5e1a369…` (нативный ETH) | **$4 393.39 = 91.3%** (1.8232 ETH) |
| − газ | $5.35 = 0.1% |
| = солверу **до свопа/слиппеджа** | **$415.79 = 8.6%**, в среднем $9.67 на ликвидацию |

Вывод тот же, что на Arbitrum: **конкурировать внутри Atlas-аукциона невыгодно** — 8.6%
гросс минус слиппедж на тонких cbXRP/cbDOGE/cbADA.

🎯 **Что реально доступно:** сегмент ПОСЛЕ разлока/cutoff — 27 ликвидаций на **$305.18**
(6% премии ночи), его берут не-Atlas боты (`0x851b684d` $178, `0x03eab233` $38, …), заходя в
тот же блок сразу за разлоком. Наш `svr_apply_scheduler` для этого и написан, но подписан на
**1 агрегатор** вместо 8 — `DUAL_AGGREGATOR_ASSETS` унаследован с Arbitrum
({WETH,WBTC,LINK,ARB,AAVE}), а на Base SVR-фиды это cbXRP/cbADA/cbDOGE/cbBTC/tBTC/SOL.
Подробности → [[project-le-base-svr-readiness-verdict-2026-09-01]].
