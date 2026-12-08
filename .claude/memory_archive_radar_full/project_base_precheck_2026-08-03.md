---
name: project-base-precheck-2026-08-03
description: "Base précheck (census заёмщиков + OEV/монополист-проверка) перед стартом le-base — тезис \"строить под Base\" подтверждён фактически"
metadata: 
  node_type: memory
  type: project
  originSessionId: 2b7a81f6-2c60-4154-adf0-8be21c4038e2
  modified: 2026-08-03T20:57:19.003Z
---

2026-08-03: перед стартом нового движка `le-base/` (Base) сделали то, что НЕ
сделали перед Arbitrum — факт-проверку рынка на месте, а не по gross-потоку.
Папка `le-base/` создана (пока только `docs/` + `research/`, самого движка
нет), главный документ — `le-base/docs/PRECHECK_BASE_2026-08-03.md`.

**Census активных заёмщиков (RAW subgraph/API snapshot, аналог "25,953 active"
на Aave Arbitrum):**
- Aave v3 Base: **92,746** (официальный субграф `aave/protocol-subgraphs`, id
  `GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF` — НЕ Messari-версия
  `D7mapexM5ZsQckLJai2FawTKXJ7CqYGKM8PErnS3cJi9`, у той другая схема).
  Сверка: тот же RAW-запрос на Arbitrum subgraph `DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B`
  дал 91,407 — почти идентично Base, при том что прод-БД показывает только
  25,953 active. Разница — RAW subgraph seed vs он-чейн-верифицированный
  прод-census; **это НЕ ошибка, а разные слои**, полезно помнить при чтении
  любых будущих subgraph-census цифр.
- Morpho Blue Base: **31,466+** (blue-api.morpho.org/graphql, chainId=8453,
  недосчитано — один рынок USDC/cbBTC $1.3B долга упёрся в лимит API
  `skip≤10000`). Arbitrum тем же методом — 1,738. Base ×18+.
- Compound v3 Base: **1,572** (community-субграф papercliplabs, рынок WETH не
  досчитан — индексаторы не ответили). Arbitrum — 3,959. **Единственный
  протокол, где Arbitrum БОЛЬШЕ Base** (согласуется с TVL $66M vs $21.5M).

**OEV/монополист (Layer C, bid-scan по receipt-логам, 90д):**
- Aave Base: 87.7% gross маршрутизируется через Atlas EntryPoint (как на
  Arbitrum), НО бид/gross только **8.6%** (не 96%, как Arbitrum Aave) — на
  Base серчерам остаётся кратно больше денег. Приор "captured как Arbitrum"
  не подтвердился по глубине захвата.
- Morpho Base: Atlas-маркер найден лишь в **0.1%** (9/7668 tx). 98.4% вызовов
  идут через собственные liquidator-контракты серчеров (это норма, не признак
  захвата — топ-получатель держит лишь 24.6%, нет монополии). Второй канал
  (Pyth Express Relay) сам сворачивается DAO-голосованием `OP-PIP-124` в 2026,
  и на практике его следов не найдено. Приор "неизвестно, make-or-break"
  разрешился В ПОЛЬЗУ тезиса.
- Compound Base (закрыто 2026-08-03, тем же днём чуть позже): бид/gross на
  atlas-сегменте только **4.9%** — захвачен даже слабее Aave Base (8.6%).
  Atlas реже участвует в маршрутизации вообще (40.6% объёма vs 87.7% у Aave).
  Третий подтверждающий сигнал в пользу тезиса.

**Форензика "второго Atlas" (2026-08-03, отдельный заход по просьбе
пользователя — "а может есть ещё игроки такого масштаба, которых Atlas-only
детект не увидит?"):** скрипты §OEV жёстко зашиты на один EntryPoint-адрес +
топик `SolverTxResult` — любой другой relay они бы молча отнесли к DIRECT.
Построили полное распределение `tx.to` (не только "via Atlas?" bool) +
форензику топ-адресов DIRECT-сегмента на всех трёх протоколах: байткод
(контракт/EOA) + разнообразие `tx.from` на сэмпле. **Результат: второго
multi-tenant OEV-relay не найдено нигде.** Самый подозрительный кейс —
Compound-адрес с 40.2% gross всего за 4 tx (почти = доле Atlas 40.6%!) —
оказался неверифицированным gas-golfed ботом (selector `0x00000000`, обычный
приём проф.серчеров), receipt = absorb→UniV3 swap→unwrap, без bid-события.
На Morpho топ-2 DIRECT-адреса — вэнити-фермы кошельков (`0xc0ffee...` ×34)
одного оператора, не shared-relay. Pyth Express Relay (второй канал, который
`_oev_registry/registry.md` требовал проверить и не проверили) — подтверждён
мёртвым: код `express_relay/` убран из репозитория `pyth-network/pyth-crosschain`,
продукт свёрнут `OP-PIP-124`. Метод и его ограничение (не ловит аукцион,
вшитый прямо в Pool/Comet/core, а не как внешний EntryPoint) — см.
[[feedback-oev-relay-forensics-method]].

**Решение:** тезис "строить движок под Base" подтверждён фактически (не
только по TVL/gross, как раньше), теперь по всем трём протоколам и с
проверкой на скрытых конкурентов Atlas. Приоритет: Morpho (крупнейший пирог,
$92.5M/90д, чист от OEV) → Aave (почти бесплатный add-on, 8.6% captured) →
Compound (мелкий, 4.9% captured, отложить). Дальше —
[[project-market-map-multichain-funnel]] как следующий шаг воронки поиска
рынков за пределами Base.

Открытые хвосты (не блокеры): Compound WETH-рынок недосчитан census'ом; для
Aave Base остался только bid-scan (Layer C первый сигнал), не полный
net-trace с prestateTracer (опционально, 8.6% уже достаточно контрастно с
96% Arbitrum).

См. также [[feedback-web3py-hex-and-cloudflare-gotchas]] — технические баги,
пойманные при написании этих скриптов, актуальны для любых будущих
он-чейн-трейс скриптов.
