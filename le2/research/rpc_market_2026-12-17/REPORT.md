# Бесключевые WSS Base: пять кандидатов вместо одного

Сводка на 17.12.2026. У Base нет нативного бесключевого WebSocket. Официальные точки Base: только HTTP `mainnet.base.org` для чтения и `mainnet-sequencer.base.org` для отправки tx. Документация прямо говорит, что `eth_subscribe` (`newHeads`, `logs`) на публичных точках недоступен ([Base RPC overview](https://docs.base.org/base-chain/api-reference/rpc-overview.md)). В агрегаторах (DefiLlama extraRpcs, ethereum-lists, chainlist) wss для Base записаны всего у шести провайдеров: PublicNode, dRPC, Pocket, Tenderly, BlockReq и SwiftNodes (у последнего подписки только с ключом). С сервера le2-base 17.12 рабочим оказался один PublicNode: `logs` 306/306 на 129 адресах. Исследователи нашли ещё три новых бесключевых WSS, которые заявляют `logs` + `newHeads` или отдали их с Mac: **Blockmachine, Sentio и BlockReq**. Есть и четвёртый, NodeFlare, у него пока подтверждён только `newHeads`. **Всё это проверено с Mac (IP Турции), не с сервера.** С Mac же работали Tenderly WS и dRPC WS, а с AWS они отказали. Значит, у части провайдеров лимит зависит от IP или облака, и каждый кандидат надо перепроверить с le2-base. Для HTTP getLogs картина богаче: около десяти узлов приняли 20 адресов на запрос (с Mac). Это может снять главный узкий порог — 10 адресов у PublicNode, из-за которого выходит около 16 запросов в секунду. Бесплатные тарифы с ключом WS-поток логов на блоках по 200 мс не тянут: суточная или месячная квота сгорает за часы. На потом они годятся только для узкого HTTP-опроса.

## Нативный Base даёт только HTTP, и с октября он слабее

Публичные точки Base «бесплатные, с лимитом, best effort, не для продакшна». Числовых лимитов Base не публикует ([Base docs: Connecting](https://docs.base.org/base-chain/quickstart/connecting-to-base)). **С 08.10.2026 `mainnet.base.org` перестал отдавать `debug`/`trace`/`txpool` и снизил лимит чтения** ([status.base.org](https://status.base.org/incidents/jrs0dpj60tqz)). Проба с Mac 17.12 и Spectrum Nodes 03.11 видели 429 на `eth_getLogs` с первого запроса ([Spectrum Nodes](https://spectrumnodes.com/blog/base-chain-id-and-rpc-endpoint)). Flashblocks кончились вместе с Denim 05.11.2026, а **`wss://mainnet.flashblocks.base.org/ws` выключен 19.11.2026** ([Base Flashblocks apps](https://docs.base.org/base-chain/flashblocks/apps)). `mainnet-preconf.base.org` из документации пропал. Наша проба с сервера показала, что `logs`-подписку он отклоняет. WSS-рукопожатие с `mainnet.base.org` получает 405. `developer-access-mainnet.base.org` не отвечает, DefiLlama его убрал. CDP Node от Coinbase не бесключевой: 10M BU/мес, около 50 rps, и с января 2026 нужна карта ([CDP rate limiting](https://docs.cdp.coinbase.com/node/docs/rate-limiting)). Вывод: на нативных точках остаются только холодные чтения, головы по HTTP и отправка tx.

## WSS-кандидаты: PublicNode плюс три новых с logs

Пометки в столбцах проб. **«Сервер»** — проба с le2-base (AWS us-east-1) 17.12, коммит fd995ac. **«Mac»** — разовая лёгкая проба 17.12 ≈12:00 UTC с турецкого IP: `newHeads` + `logs` на 1 адрес (USDC), 6 с. Пока это не вердикт, нужен повтор с сервера.

| WSS URL | Заявлено (документация) | Сервер 17.12 | Mac 17.12 | Приоритет пробы |
|---|---|---|---|---|
| `wss://base-rpc.publicnode.com` (+ `wss://base.publicnode.com`) | лимиты не публикуются | ✅ logs 306/306, 129 адресов | heads 30, logs 179 | уже основной |
| `wss://rpc-base.blockmachine.io` | **`logs` + `newHeads`**, без ключа, 60 RU/мин на IP, до 22 соединений, без архива ([Blockmachine Base](https://blockmachine.io/base-rpc)) | не пробовали | heads 29, logs 163, ошибок нет | **1** |
| `wss://base.rpc.sentio.xyz` | документации о лимитах нет | не пробовали | heads 30, logs 207, ошибок нет | **1** |
| `wss://base-rpc.blockreq.com/` (в ethereum-lists — `/v1/rpc/public`) | 100 вызовов / 20 с на IP ([BlockReq](https://base-rpc.blockreq.com/)) | не пробовали | heads 28, logs 170, но «Rate limit reached… sign up» | 2 |
| `wss://rpc.nodeflare.app/base/ws/public` | `newHeads` в примере, 50 запр./10 с на IP, тяжёлые методы урезаны ([NodeFlare docs](https://nodeflare.app/docs/endpoints/base)) | не пробовали | не пробовали | 2 (скорее только головы) |
| `wss://base.gateway.tenderly.co`, `wss://gateway.tenderly.co/public/base` | цифр нет ([Tenderly RPC](https://docs.tenderly.co/node/rpc-reference)) | ❌ 429 (с 04:37) | heads 30, logs 169 | 3 (повтор: может, отпустит) |
| `wss://base.drpc.org` | по документации WS на Free нет ([dRPC limits](https://drpc.org/docs/howitworks/ratelimiting)); SwiftNodes 13.12 — «paid plan required» ([SwiftNodes](https://swiftnodes.io/public-rpc/base)) | ❌ закрывает без данных | heads 29, logs 207 | 3 |
| `wss://base.api.pocket.network` | есть в DefiLlama ([extraRpcs](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js)) | не пробовали | ❌ 402 Payment Required | низкий |

Главный открытый вопрос по Blockmachine и BlockReq — тратит ли **каждое событие подписки** квоту на IP. Если тратит, 60 RU/мин на 160 адресах и событиях каждые 200 мс кончатся за секунды. Косвенно проба с Mac говорит, что не тратит: Blockmachine отдал 163 лога за 6 с без отказа, хотя 6 с — это всего около 6 RU. Но это 1 адрес, а не 160. Лимит адресов в `logs`-фильтре не документирован ни у кого. Его надо мерить с сервера на 129–160 адресах, как мы мерили PublicNode.

## Узлы для getLogs: десяток принимает 20+ адресов, PublicNode — только 10

Столбцы «20 адр.» и «потолок блоков» — проба с Mac, окно у головы. «Сервер» — проба le2-base 17.12. Архив: `eth_getBalance` на 500 000 блоков назад (Mac).

| HTTP URL | 20 адр. (Mac) | Потолок блоков | Архив | Сервер 17.12 / заявлено | Оценка |
|---|---|---|---|---|---|
| `https://base-rpc.publicnode.com` | ❌ «max 10 addresses» | 10 000+, предел 20 000 результатов | да | ≤10 адресов | в работе, режем по 10 |
| `https://base.gateway.tenderly.co` | ✅ | 1 000+, предел 20 000 результатов | да | все адреса, но **9/10 → 429** на пачках | только размеренно |
| `https://base-public.nodies.app` (+ `base-pokt.nodies.app`) | ✅ | 50 | да | ≤50 блоков, все адреса | в работе |
| `https://base.drpc.org` | ✅ | 100 (код 35) | да | ≤100 блоков, нестабилен | в работе |
| `https://base-mainnet.public.blastapi.io` | — | 10 | да | ≤10 блоков; провайдер закрыт с 10.2025 ([Bware](https://bwarelabs.com/blog/important-blastapi-sunsetting-keep-your-apps-running-on-alchemy-2)) | хрупкий |
| `https://rpc-base.blockmachine.io` | ✅ | 10 000 | **нет** | 60 RU/мин на IP ≈ 1 rps ([Blockmachine](https://blockmachine.io/public-rpc-endpoints)) | **новый**, мало rps |
| `https://base.public.blockpi.network/v1/rpc/public` | ✅ | 5 000 | да | новый хост, старый требует ключ | **новый кандидат** |
| `https://8453.rpc.thirdweb.com` | ✅ | 1 000+ (предел размера ответа) | да | без clientId | **новый кандидат** |
| `https://rpc.nodeflare.app/base/public` | ✅ | 1 000+; SwiftNodes 13.12 — 10 000+ | да | 50 запр./10 с; getLogs «урезан» по документации ([NodeFlare](https://nodeflare.app/docs/endpoints/base)) | **новый кандидат** |
| `https://base-rpc.blockreq.com/v1/rpc/public` | ✅ | только последние 1 024 блока | нет | ≈5 вызовов/с на IP, батч ≤100 | **новый**, для головы годится |
| `https://rpc.baseazul.dev` | ✅ | 1 000 | да | оператор неизвестен | запас |
| `https://rpc.degenprotocol.io/base` | ✅ (разово 502) | 1 000+; SwiftNodes — 10 000+ | да | оператор неизвестен | запас |
| `https://base.api.pocket.network` | ⚠ 10 на части бэкендов | 10 000 | да | децентрализован, бэкенды разные | только по 10 адресов |
| `https://base.rpc.sentio.xyz` | ✅ | 100 | да | — | запас |
| `https://base.daybreak-rpc.network` | ✅ | 2 000 | нет | хранит логи 14 дней | запас |
| `https://base-mainnet.gateway.tatum.io` | ✅ | 100 | нет | ≈5 запр./мин ([Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/)) | непригоден |
| `https://public.1rpc.io/base` | ✅ | 50 | да | **200 запросов в день** | непригоден для потока |
| `https://base.blockscout.com/api/eth-rpc` | не пробовали | ≤1 000 логов на ответ | — | индексатор, WS нет ([Blockscout](https://docs.blockscout.com/devs/apis/rpc/eth-rpc)) | холодный запас |
| `https://base.rpc.blxrbdn.com` | ❌ 429 (Mac) | SwiftNodes — 10 000+, отстаёт на 15 блоков | да | tracking = yes | перепроверить |
| `https://api.willow.tech/v1/rpc/8453/public` | не пробовали | — | — | OpenChainBench: p50 28 мс, 99,98 % ([OCB](https://openchainbench.com/benchmarks/base-rpc)) | перепроверить |

Для дочитки около 160 пулов в окне ≤15 блоков ширина диапазона почти ни у кого не мешает. Мешают адреса на запрос и rps на IP. Если с сервера подтвердится, что BlockPI, thirdweb, NodeFlare, Tenderly или Blockmachine принимают все 160 адресов, дочитку можно разложить на 3–4 узла по одному запросу на каждый. Это вместо 16 кусков по 10 адресов на PublicNode.

## Узлы для eth_call и холодных чтений

`eth_call` у бесключевых закрыт реже, чем getLogs. Здесь важнее задержка и отставание от головы. Задержки ниже — из сторонних мониторов (OpenChainBench 17.12 и SwiftNodes 13.12, с их серверов). Отставание SwiftNodes — разовый снимок.

| HTTP URL | Задержка / успех (сторонние мониторы) | Замечание |
|---|---|---|
| `https://base-rpc.publicnode.com` | p50 79 мс, 100 % ([OCB](https://openchainbench.com/benchmarks/base-rpc)) | в работе |
| `https://gateway.tenderly.co/public/base` | p50 94 мс, 100 % ([OCB](https://openchainbench.com/benchmarks/base-rpc)) | 429 на пачках с AWS |
| `https://mainnet.base.org` | p50 104 мс, 100 % | лимит чтения снижен 08.10 |
| `https://api.willow.tech/v1/rpc/8453/public` | p50 28 мс, 99,98 % | новый, лимиты не опубликованы |
| `https://base-pokt.nodies.app` | p50 133 мс, 99,95 % | второй хост Nodies |
| `https://base.drpc.org` | p50 88 мс, **85,71 %** | плавает |
| `https://rpc.nodeflare.app/base/public` | 17 мс, архив ([SwiftNodes](https://swiftnodes.io/public-rpc/base)) | 50 запр./10 с |
| `https://rpc.degenprotocol.io/base` | 28 мс, архив | неизвестный оператор |
| `https://api.blockvectra.com/v1/base_mainnet/public` | 19 мс | массив адресов в getLogs не принимает |
| `https://api-base-mainnet-archive.n.dwellir.com/2ccf…353c` | 30 мс, 0 блоков отставания | общий ключ в URL, могут отозвать |
| `https://api.zan.top/base-mainnet` | отстаёт на 118 блоков (SwiftNodes) | getLogs закрыт без регистрации |

## Мёртвые и закрытые для нас

| URL | Что видно | Источник |
|---|---|---|
| `wss://mainnet.flashblocks.base.org/ws` | выключен 19.11.2026 | [Base docs](https://docs.base.org/base-chain/flashblocks/apps) |
| `wss://mainnet.base.org` | 405, WS нет | [Base RPC overview](https://docs.base.org/base-chain/api-reference/rpc-overview.md) |
| `mainnet-preconf.base.org` | убран из документации; `logs` отклоняет (сервер) | проба le2-base |
| `https://developer-access-mainnet.base.org` | не отвечает, убран из DefiLlama | [SwiftNodes](https://swiftnodes.io/public-rpc/base) |
| `wss://base.callstaticrpc.com` | убран из DefiLlama | [extraRpcs history](https://github.com/DefiLlama/chainlist/commits/main/constants/extraRpcs.js) |
| `https://base.lava.build` | 410 «discontinued»: Lava оставила только поощряемые сети | [Lava blog](https://lavanet.xyz/blog/realigning-our-rpc-infrastructure) |
| `https://base.llamarpc.com` | 525 на всех вызовах | [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/) |
| `https://base.meowrpc.com`, `endpoints.omniatech.io` | 500 / 521 | проба Mac, убраны из DefiLlama |
| `https://base.api.onfinality.io/public` (+ ws) | 429 с первого запроса, «apply a key» | проба Mac |
| `https://base.blockpi.network/v1/rpc/public` (старый хост) | «Apikey not found» | проба Mac |
| `wss://base-public.nodies.app`, `wss://base-mainnet.public.blastapi.io` | 503 / 403 | сервер и Mac совпали |
| `wss://1rpc.io/base`, ZAN wss, BlockPI wss, thirdweb wss, xrpc/tatum/daybreak wss | 400 / 403 / 405 / нет апгрейда | проба Mac |
| `wss://rpc.swiftnodes.io/ws/base` | подписки только с ключом; HTTP без ключа 2 rps | [SwiftNodes](https://swiftnodes.io/public-rpc/base) |
| Grove (`gateway.pokt.network`, `rpc.grove.city`) | компания закрыта в 07.2026 | [Chainstack migration](https://docs.chainstack.com/docs/migrating-from-grove-to-chainstack.md) |
| Envio HyperRPC `base.rpc.hypersync.xyz` | с 2026 без токена 401 | [Envio docs](https://docs.envio.dev/docs/HyperRPC/overview-hyperrpc) |
| hostdefi, routeme.sh, numa, satelink, driftguard, rpcfree, therpc, notadegen, stackup, diamondswap, keccak, hairylabs, poolz, subquery, gateway.fm, unifra | 403 / 404 / 429 «sign up» / таймаут / DNS / сняты из списков | Mac, [extraRpcs](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js) |

## Бесплатные тарифы с ключом: WS сгорает за часы, getLogs тянут двое

При блоках 200 мс и около 2,2 млн лог-событий в сутки (≈160 адресов) оплата за каждое событие съедает любую бесплатную квоту. Опрос getLogs 1 раз в секунду — это около 2,6 млн запросов в месяц.

| Тариф | Квота / rps | WS и цена события | getLogs | Хватит на WS-логи? | Хватит на getLogs 1/с? |
|---|---|---|---|---|---|
| Chainstack Developer | 3M RU/мес, 25 rps, 1 RU на вызов ([pricing](https://chainstack.com/pricing/)) | да, событие = 1 RU | 100 блоков, `fromBlock` не дальше 127 от головы ([docs](https://docs.chainstack.com/docs/understanding-eth-getlogs-limitations.md)) | ≈1,4 дня | **да**, запас ≈13 % |
| dRPC Free (ключ) | 50M CU / 30 дней, 25 rps ([pricing](https://drpc.org/pricing)) | подписка и событие по 20 CU ([CU](https://drpc.org/docs/pricing/compute-units)) | 100 блоков | ≈1 день | ≈0,95 запр./с |
| OnFinality Free | 400k ответов/сут, 40/с ([OnFinality](https://onfinality.io/networks/base)) | события считаются | вес неизвестен | часы | возможно, если вес getLogs = 1 |
| Alchemy Free (только бесплатный) | 30M CU/мес; 300 или 500 CU/с — источники расходятся ([pricing](https://www.alchemy.com/pricing)) | 0,04 CU/байт ≈ 40 CU за событие ([WS pricing](https://alchemy.com/support/how-are-websockets-priced)) | **10 блоков**, 60 CU | ≈8 ч | ≈6 дней |
| Infura Core | 3M (или 6M) кредитов/сут ([pricing](https://www.infura.io/pricing)) | `logs` 300 за блок, `newHeads` 50 ([credits](https://docs.infura.io/get-started/pricing/credit-cost.md)) | 255 кредитов за вызов | 30–60 мин | ≈3 ч/сут |
| NodeReal Free | 10M CU/мес, 150 CUPS на ключ ([plan](https://docs.nodereal.io/docs/pricing-plan)) | WS на Base не подтверждён | — | нет | ≈0,08 запр./с |
| GetBlock Free | 50k CU/сут, 20 rps ([pricing](https://getblock.io/pricing.md)) | да | дороже обычного | нет | нет |
| Dwellir Free | 100k ответов/сут, 20 rps ([Base](https://www.dwellir.com/networks/base)) | событие = 1 ответ | по отзыву исключён | нет | нет |
| CDP Node | 10M BU/мес, ≈50 rps, **нужна карта** | не описан | — | — | ≈0,13 запр./с |
| BlockPI, Lava, Validation Cloud | цифры не опубликованы | BlockPI WS на Base есть ([BlockPI](https://blockpi.io/chain/base)) | BlockPI 5 000 блоков с фильтром | ? | проверить |
| Tenderly Free, QuickNode, Moralis, NOWNodes, Tatum | без API / только пробный месяц / без самостоятельного free / 100k кредитов на весь срок | — | — | нет | нет |

Несколько ключей внутри одного аккаунта квоту не умножают: у NodeReal и Alchemy пул общий. Разрешение держать несколько бесплатных аккаунтов не нашлось ни в одних условиях использования. Ротацию аккаунтов стоит считать нарушением, а у dRPC лимит, судя по всему, вообще считается на IP.

## Заключение

Расширять бесключевую WSS-карту есть куда, но немного. Реальные кандидаты на второй и третий поток логов — **Blockmachine и Sentio**, за ними BlockReq. NodeFlare годится как запасной источник голов. Tenderly и dRPC с облачного IP режут, и бесключевое там скорее не вернётся. Расхождение Mac и AWS — это главный урок исследования: зелёная строка в любом публичном мониторе или в пробе с домашнего IP ничего не говорит о поведении из us-east-1. Поэтому порядок такой. Первым делом — проба с le2-base: подписка `logs` на 129–160 адресов по 10 минут на Blockmachine, Sentio, BlockReq, NodeFlare, плюс повтор Tenderly и dRPC; считаем пропуски против PublicNode и 429. Отдельно на HTTP измеряем, сколько адресов (20/50/160) и сколько запросов в секунду на IP держат BlockPI, thirdweb, NodeFlare, Blockmachine, baseazul, degenprotocol, willow и blxrbdn. Если хотя бы два узла примут все 160 адресов, нагрузка дочитки перестанет упираться в 10 адресов PublicNode. Тогда отставание дочитки, при котором движок разом снимает пулы с маршрутов, станет редким событием, а не нормой. Из ключевых тарифов на потом есть смысл держать в виду только Chainstack Developer и dRPC-ключ, и только для HTTP-опроса: WS-логи на бесплатном ключе при блоках 200 мс экономически невозможны.
