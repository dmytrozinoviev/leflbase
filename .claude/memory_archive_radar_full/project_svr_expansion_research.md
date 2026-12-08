---
name: project-svr-expansion-research
description: SVR/OEV-проверка целевых рынков strategy_expansion перед разработкой — план и реестр Фазы 0
metadata: 
  node_type: memory
  type: project
  originSessionId: c5d19f1b-573b-44f8-bc7e-2ef6e0f5eec3
---

**2026-06-16:** перед разработкой новых стратегий из `strategy_expansion/` проверяем
SVR/OEV-рекаптур тем же методом, что вскрыл Aave Arbitrum (~99% бонуса → протоколу).
`strategy_expansion` мерил только **gross**-поток — ту же метрику, что обманула нас на
Aave в 15–35×. Тулкит и план — в `/Radar/liquidator_market_analysis/`.

**План:** `liquidator_market_analysis/SVR_EXPANSION_PLAN.md`. Сиквенс: Фаза 0 реестр ✅ →
Фаза 1 обобщить тулкит (вход = JSON-листы strategy_expansion) → Фаза 2 Arb Morpho →
Фаза 3 Arb Compound (де-риск метода на готовой Arb-инфре) → **Фаза 4 Base Morpho 🎯
(make-or-break, ~94% тезиса Base, $92.5M/90д)** → Фаза 5 Base Aave → Фаза 6 Base
Compound + OP Aave. Всё read-only через Alchemy Arb/Base — сервер у секвенсера НЕ
нужен. Решение «строить Base-инстанс» — ПОСЛЕ Фазы 4.

**Фаза 0 реестр** (`_oev_registry/registry.md`):
- Atlas (Chainlink SVR) EntryPoint v1.6.4: Arb `0x8ad1aE9D…86C1`, **Base `0x583dcFef0D240DC80753F0F0B26513feE27D9B77`** (verify: 24.5 KB кода), BNB `0x21B7d28B…`.
- **Optimism: Atlas НЕ задеплоен** → OP структурно вне SVR (единственный наш чейн без Chainlink-рекаптура; но поток мелкий $712k/90д).
- Aave SVR-фиды на Base/Arb (все мажор-активы) approved конец марта 2026 → Base/Arb Aave сильный приор «captured».
- **Второй канал рекаптура — Pyth Express Relay** (Re7 использует на Base Morpho) → детект слоя C должен покрывать ОБА (Atlas + Pyth ER), не только Atlas. Адрес Pyth ER резолвить эмпирически из данных.

**Фаза 2 — Arbitrum Morpho** (`arbitrum/morpho_blue/FINDINGS.md`, 2026-06-16): скан
`scripts/morpho_oev_scan.py` (getLogs+receipt по Alchemy Arb, БЕЗ дашборда/трейса).
2104 ликвидаций/90д: **0% Atlas/SVR, 0 бидов, 100% DIRECT** — edge НЕ съеден протоколом
(в отличие от Aave). НО: «1 бот=97%» = артефакт count (фармит пыль/само-ликвидации);
по деньгам разные акторы. Не-нулевых ликвидаций ~52, ~21 бот; крупные (>$10k) = 6 шт /
4 бота = 95% объёма. **Реальный пирог: net-трейс (prestateTracer, `scripts/morpho_net_trace.py`) 11 крупных
tx (>$1k=99.7% денег) → net $29.3k ≈ gross $27.8k за 90д на ВСЕХ** (net/gross≈100%,
рекаптуры нет; слиппедж ~5–10% на ликвидном залоге). НЕ $1.03M — это repaid; бонус сжат
LLTV (thBILL 0.945→1.7%, wstETH/WBTC 0.86→4.4%). Контраст Aave: net/gross≈6% (SVR-бид
забирает). Оба Arb-рынка = крохи, причины разные (Aave=SVR, Morpho=LLTV). Цифры обоих
ИЗМЕРЕНЫ трейсом. Ценность Morpho Arb = пилот для Base Morpho.
**Урок: поток≠профит (считать бонус через LLTV·repaid); count≠value; для net обязателен
трейс — у Morpho при оценке валюации залога был фантомный net у пулов, фикс: оценивать
только стейблы+ETH, бенефициар по net-ratio≥0.5.**

**Фаза 3 — Arbitrum Compound v3** (`arbitrum/compound_v3/FINDINGS.md`, 2026-06-16): скрипты
`compound_oev_scan.py` + `compound_net_trace.py` (getLogs AbsorbDebt по 4 Comet'ам + трейс).
Модель: absorb+buyCollateral (профит=дисконт buyCollateral, absorb/buyCollateral развязаны).
33д≈90д (весь поток в ~30д). **Частичный SVR: 43% tx через Atlas, но лишь 14% по $** —
мелочь; **big money (86% $, кит $428k) DIRECT**. Реальный net серчерам (трейс 15 крупных tx)
**$33,266 (6.3% absorbed), из них 52% = ОДИН кит $428k** → без него ~$16k как Morpho.
22 absorber'а, 79% объёма = 1 тикет, эпизодично ($10M/год в 2-3 волны). 🟡 CONDITIONAL GO.
**Ловушка повторилась: bid-sink 0x52b93fca (SVR-казна) маскировался под бенефициара — исключил.**

**Fluid Arbitrum** (`arbitrum/fluid/FINDINGS.md`, 2026-06-16): strategy SKIP ОПРОВЕРГНУТ. Разведал
архитектуру: VaultFactory ERC721 `0x324c5Dc1…` totalVaults()=91/getVaultAddress(i); ликвидация =
`LogLiquidate(address,uint256,uint256,address)` topic `0x80fd9cc6…` на vault'е; Liquidity `0x52Aa8994…`.
**Fluid = №1 на Arbitrum по объёму (1506 liq/33д) и пирогу (~$464k net/33д, ×10-30 к прочим), 0% SVR.**
penalty НЕ 0.1% (~неск.%). НО near-монополия: 1 оператор (`0x641c00a8`+`0x5969ef`, идентичный код) ~73%.
🟡 крупнейший Arb-edge, вход тяжёлый (про-бот + нестандартный адаптер). ⚠️ цифра ±~20% (мульти-токенные боты).
Скрипты ПАРАЛЛЕЛЬНЫЕ (ThreadPoolExecutor 24 воркера — 1624 tx за 5 мин вместо 30; Chainlink-цены на блоке).
**Уроки: мульти-токенных ботов валюировать по ВСЕМ токенам на Chainlink-ценах блока (иначе неоценённая
нога=фантом); денилист=ВСЕ протокол-контракты; параллелить RPC (узкое место — клиент, не RPC).**

**Dolomite Arbitrum** (`arbitrum/dolomite/FINDINGS.md`, 2026-06-17): перепроверка strategy a5 ЗАВЕРШЕНА.
Core `0x6Bd780E7…`, LogLiquidate `0x1b9e65b3…` (сигнатура подтверждена). **0% SVR.** **Малый/затухающий
пирог:** чистый профит (долг × on-chain `getLiquidationSpread()`=5%, owed-сторона события) = **~$121k/год,
~$2.7k/90д, recent 33д ≈$287** (объём был раньше в году). **Strategy «монополия 2 бота 95%» ОПРОВЕРГНУТА
(оператор был прав не верить):** по count `0xe18574`=402 ликв.=**$0 ДУСТ-фарм**; по $ лидер `0x1ff6b8` (59%)
+ `0x3380af` (всего 5 тикетов=29%). ❌ SKIP по ИЗМЕРЕННОЙ причине (малый пирог), не «монополия».
**КЛЮЧЕВОЙ УРОК: для margin-account протоколов (Dolomite) с кросс-протокольным бандлингом внешний
prestateTracer-net ЛОВИТ ЧУЖОЙ профит** (в топ-бенефициарах всплыл Fluid Liquidity `0x52aa8994` + Fluid-боты
`0x5969ef`/`0x641c00a8` — те же операторы делают Dolomite+Fluid в одной tx) → профит мерить из СОБЫТИЯ
(owed×spread), НЕ из tx-флоу. Скрипт `dolomite_event_decode.py`.
**ИТОГ: Arbitrum пройден ПОЛНОСТЬЮ — Fluid (крупнейший, $464k/33д, 1 оператор 73%), Aave (SVR 96%, $14.7k),
Compound ($33k, 1 кит), Morpho ($16k, LLTV), Dolomite (~$121k/год, затух). Приз остаётся Base Morpho.**

**Сводная таблица Arbitrum:** `arbitrum/COMPARISON.md` (Fluid/Aave/Compound/Morpho в одном 33д-окне).
Градиент SVR-рекаптура по $: Aave 96% → Compound 14% → Morpho 0%. Net серчерам: Aave $14.7k,
Morpho ~$16-17k, Compound $33k (но 52%=кит). Абсолют скромный у всех → приз = Base Morpho.

Связь: [[project_atlas_net_economics]] (метод/эталон Aave), [[project_cross_pool_arb_no_edge]].
