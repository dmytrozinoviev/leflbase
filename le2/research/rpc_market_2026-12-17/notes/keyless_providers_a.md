# Бесключевые RPC и WSS для Base mainnet (8453): провайдеры, лимиты, статус на 17.12.2026

Метод. (1) Списки URL: DefiLlama chainlist `extraRpcs.js` (запись 8453) и ethereum-lists `eip155-8453.json`. (2) Документация провайдеров. (3) **Своя живая проверка 17.12.2026 ≈ 12:00–12:20 UTC с Mac (IP Турции, не AWS le2-base)**: один `eth_blockNumber` по HTTP на каждый URL; по WS `eth_subscribe newHeads` + `logs` (адрес USDC) на 6 с; по HTTP `eth_getLogs` на 11/51/101 блок × 20 адресов, 1001/10001 блок × 1 адрес; архив = `eth_getBalance` на 500 000 блоков назад. Скрипты: `/private/tmp/claude-501/s/704465154196/scratchpad/wsprobe.py`, `gl.py`.
**Важно:** результаты с Mac расходятся с пробой с le2-base (AWS us-east-1): с Mac Tenderly WS и dRPC WS отдавали данные, с сервера — 429 / закрытие без данных. Значит, лимиты у части провайдеров на IP / на ASN облака, и перед включением в карту каждый URL надо перепроверить **с сервера**. В ячейках ниже «своя проба» = с Mac, если не сказано иначе.

## 1. Есть ли у провайдера бесключевой HTTP для Base — точные URL и статус

### Takeaway
Живы без ключа (HTTP, Mac): PublicNode (оба хоста), Tenderly (оба хоста), dRPC `base.drpc.org`, Blast, Nodies, 1RPC (оба хоста), BlockPI (только новый хост `base.public.blockpi.network`), thirdweb, Pocket `base.api.pocket.network`, Sentio, ZAN (без getLogs), mainnet.base.org (сразу 429 на getLogs), плюс новые, которых мы не пробовали: **blockmachine, nodeflare, blockreq, baseazul, degenprotocol, daybreak, tatum, blockvectra, xrpc**. Мертвы или под ключом: LlamaRPC (525), MeowRPC (500), Omniatech (521), Lava (410), OnFinality public (429 сразу), старый BlockPI (нужен ключ), `lb.drpc.org/ogrpc` (нужен ключ), старый шлюз Pokt, Gateway.fm, Unifra, SubQuery, TheRPC (DNS / таймаут).

### Cited Findings
Таблица: своя проба 17.12 (Mac), один запрос на URL. Источник списка URL — [DefiLlama extraRpcs.js](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js), [ethereum-lists eip155-8453](https://github.com/ethereum-lists/chains/blob/master/_data/chains/eip155-8453.json).

| Провайдер | HTTP URL | Статус 17.12 (Mac) |
|---|---|---|
| PublicNode | `https://base-rpc.publicnode.com`, `https://base.publicnode.com` | 200 оба |
| Tenderly | `https://base.gateway.tenderly.co`, `https://gateway.tenderly.co/public/base` | 200 оба |
| dRPC | `https://base.drpc.org` | 200; `https://lb.drpc.org/ogrpc?network=base` → 403 «Your token is invalid or expired» (нужен ключ) |
| Blast API | `https://base-mainnet.public.blastapi.io` | 200 |
| Nodies | `https://base-public.nodies.app` | 200 |
| 1RPC | `https://1rpc.io/base`, `https://public.1rpc.io/base` (новый хост в DefiLlama) | 200 оба |
| MeowRPC | `https://base.meowrpc.com` | 500 «internal server error» — мёртв |
| LlamaRPC | `https://base.llamarpc.com` | 525 (Cloudflare SSL) — мёртв; убран из DefiLlama |
| OnFinality | `https://base.api.onfinality.io/public` | 429 с первого запроса («apply an OnFinality API key») |
| ZAN | `https://api.zan.top/base-mainnet` | 200 на blockNumber; getLogs → 403 «not available for unregistered accounts» |
| Omniatech | `https://endpoints.omniatech.io/v1/base/mainnet/public` | 521 — мёртв; убран из DefiLlama |
| BlockPI | старый `https://base.blockpi.network/v1/rpc/public` → 503 «Apikey not found»; **новый `https://base.public.blockpi.network/v1/rpc/public` → 200** |
| Lava | `https://base.lava.build` | 410 «This endpoint has been discontinued» |
| thirdweb | `https://8453.rpc.thirdweb.com` | 200 без clientId |
| Gateway.fm | `https://base.gateway.fm` | нет ответа (DNS/таймаут) |
| Unifra | `https://base-mainnet.unifra.io` | нет ответа (DNS/таймаут) |
| Pokt / Grove | **`https://base.api.pocket.network`** → 200; старый `https://base-mainnet.gateway.pokt.network/v1/lb/public` → нет ответа |
| SubQuery | `https://base.rpc.subquery.network/public` | нет ответа (DNS) |
| TheRPC | `https://rpc.therpc.io/base` | нет ответа (DNS/таймаут) |
| Sentio | `https://base.rpc.sentio.xyz` | 200 |
| Base (Coinbase) | `https://mainnet.base.org` | 200 на blockNumber, getLogs сразу 429 «request limit reached»; `developer-access-mainnet.base.org` — нет ответа |
| **Новые (нет в нашей карте)** | `https://rpc-base.blockmachine.io`, `https://rpc.nodeflare.app/base/public`, `https://base-rpc.blockreq.com/v1/rpc/public`, `https://rpc.baseazul.dev`, `https://rpc.degenprotocol.io/base`, `https://base.daybreak-rpc.network`, `https://base-mainnet.gateway.tatum.io`, `https://api.blockvectra.com/v1/base_mainnet/public`, `https://xrpc.cl/base` | все 200 |
| Новые, мёртвые | `https://lb.routeme.sh/rpc/evm/8453` (429 «sign up»), `https://base.rpc.blxrbdn.com` (429), `https://rpc.numa.network/base` (таймаут), `https://rpc.hostdefi.com/api/rpc/base` (403 HTML), `https://rpc.satelink.network/rpc/base` (404), `https://rpcfree.com/base-rpc` (301), `https://rpc.driftguard.live/base` (таймаут) | — |

- Lava официально сузил публичные точки до «incentivized chains» (партнёрские пулы), Base туда не входит; Lava Public RPC page перечисляет живыми NEAR, Arbitrum, Filecoin, Hedera, Movement — [Lava: Realigning Our RPC Infrastructure](https://lavanet.xyz/blog/realigning-our-rpc-infrastructure); [Lava Public RPC](https://lavanet.xyz/lava-public-rpc). Наш 410 подтверждает закрытие для Base.
- В текущей записи DefiLlama для 8453 нет LlamaRPC, Omniatech, Lava, SubQuery, TheRPC, Unifra, Gateway.fm, Thirdweb; BlockPI указан как `base.public.blockpi.network`, 1RPC как `public.1rpc.io/base`, Pokt как `base.api.pocket.network` (+ `wss://`) — [DefiLlama extraRpcs.js](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js).
- ethereum-lists для Base перечисляет `wss://base.gateway.tenderly.co`, `wss://base-rpc.publicnode.com`, `wss://base-rpc.blockreq.com/v1/rpc/public`, `https://rpc.baseazul.dev`, `https://rpc.satelink.network/rpc/base`, `https://xrpc.cl/base`, `https://base.daybreak-rpc.network`, `https://api.blockvectra.com/v1/base_mainnet/public` — [ethereum-lists eip155-8453.json](https://github.com/ethereum-lists/chains/blob/master/_data/chains/eip155-8453.json).
- Chainstack (тест 02.12.2026 на Ethereum): LlamaRPC отвечает 525 на каждый вызов, включая WS — то же, что у нас на Base — [Chainstack: Free Ethereum RPC in 2026](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- Публичные точки Base (mainnet.base.org) — «rate limited, best effort, not for production» — [Base docs: node providers](https://docs.base.org/tools/node-providers) (по выдаче поиска).

### Inferences
- Для починки «упавших» из нашей пробы: BlockPI — сменить хост на `base.public.blockpi.network`; Pokt — `base.api.pocket.network`; 1RPC — оба хоста одинаковы; LlamaRPC, MeowRPC, Omniatech, Lava, SubQuery, OnFinality — альтернативных бесключевых URL не нашёл, считать выбывшими.
- Мелкие «новые» узлы (baseazul, degenprotocol, daybreak, nodeflare, blockmachine, blockreq, xrpc) — неизвестные операторы без SLA; годятся как холодный запас и для дочитки getLogs, но не как единственный источник.

### Gaps
- Gateway.fm, Unifra, TheRPC, SubQuery: не нашёл документированных новых хостов для Base; возможно, требуют регистрации. Не проверял их сайты.
- Операторы baseazul / degenprotocol / daybreak / driftguard / blockvectra — кто это, неизвестно.

## 2. Публичные WSS: у кого есть, работают ли подписки logs

### Takeaway
С Mac бесключевые WSS, реально отдающие и `newHeads`, и `logs` (6 с: ~30 голов = каждый блок 200 мс, 160–210 логов USDC): **PublicNode (оба хоста), Tenderly (оба хоста), dRPC `wss://base.drpc.org`, Sentio `wss://base.rpc.sentio.xyz`, blockmachine `wss://rpc-base.blockmachine.io`**, и blockreq (подписка открылась, но часть запросов — «Rate limit reached»). Остальные WSS отказывают на рукопожатии. Sentio и blockmachine — **новые кандидаты** на третий/четвёртый поток логов; dRPC и Tenderly с сервера давали отказ — нужна перепроверка с le2-base.

### Cited Findings
Своя проба 17.12 (Mac), подписки newHeads + logs(address=USDC), 6 с:

| WSS URL | Результат |
|---|---|
| `wss://base-rpc.publicnode.com`, `wss://base.publicnode.com` | heads 30, logs 179, ошибок нет |
| `wss://base.gateway.tenderly.co`, `wss://gateway.tenderly.co/public/base` | heads 30, logs 169, ошибок нет (с le2-base 17.12 — 429) |
| `wss://base.drpc.org` | heads 29, logs 207 (с le2-base — закрытие без данных) |
| `wss://base.rpc.sentio.xyz` | **heads 30, logs 207, ошибок нет — новый** |
| `wss://rpc-base.blockmachine.io` | **heads 29, logs 163, ошибок нет — новый** |
| `wss://base-rpc.blockreq.com/v1/rpc/public` | heads 28, logs 170, но ошибки «Rate limit reached… sign up to double your free rate limit» |
| `wss://base-mainnet.public.blastapi.io` | 403 |
| `wss://base-public.nodies.app` | 503 |
| `wss://1rpc.io/base`, `wss://public.1rpc.io/base` | 400 |
| `wss://base.api.pocket.network` | **402** (Payment Required) — несмотря на запись в DefiLlama |
| `wss://base.public.blockpi.network/v1/ws/public` | 403 |
| `wss://api.zan.top/base-mainnet` | 400; `wss://api.zan.top/node/ws/v1/base/mainnet/public` — 403 |
| `wss://base.api.onfinality.io/public-ws` и `/public` | 429 |
| `wss://8453.rpc.thirdweb.com` | редирект на https://thirdweb.com/8453 — WS нет |
| `wss://mainnet.base.org`, `wss://xrpc.cl/base`, `wss://base-mainnet.gateway.tatum.io`, `wss://base.meowrpc.com` | 405 (WS нет) |
| `wss://base.daybreak-rpc.network` | отвечает 200 без апгрейда — WS нет |
| `wss://base.llamarpc.com` | 525 |

- DefiLlama перечисляет бесключевые WSS для Base только у PublicNode, dRPC и Pokt — [DefiLlama extraRpcs.js](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js); ethereum-lists — Tenderly, PublicNode, blockreq — [ethereum-lists](https://github.com/ethereum-lists/chains/blob/master/_data/chains/eip155-8453.json).
- Документация dRPC: WebSocket на Free по документации не входит, но `wss://eth.drpc.org` принимал `newHeads` без ключа (тест Chainstack 02.12.2026); пачки ≤ 3; таймаут 2 с; фильтры (`eth_newFilter`) по умолчанию выключены — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/); [dRPC: rate limiting](https://drpc.org/docs/howitworks/ratelimiting).
- 1RPC отказывает WSS с HTTP 400 (Chainstack, Ethereum) — совпадает с нашим на Base — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- Tenderly: без ключа запросы идут на «public Tenderly RPC endpoint, which carries public endpoint limits»; WS — схема `wss://`; цифр публичных лимитов в доступных страницах нет — [Tenderly RPC reference](https://docs.tenderly.co/node/rpc-reference).

### Inferences
- Самая перспективная замена для «второго/третьего WSS-потока логов» — **Sentio и blockmachine** (оба отдали подписку logs без ошибок), затем dRPC и Tenderly, если с AWS IP они перестанут резать (на сервере 17.12 — нет).
- Лимит на число адресов в logs-подписке ни у кого за 6 с не проявился (мы подписывали 1 адрес) — проверка на 160 адресах обязательна с сервера.

### Gaps
- Лимиты на число одновременных WS-соединений / подписок с одного IP не нашёл ни у одного провайдера в документации.
- Sentio и blockmachine: документации о публичных лимитах не нашёл (поиск по Sentio RPC ничего не дал); устойчивость на часах — неизвестна.
- Не проверено, сколько адресов допускает logs-фильтр WS у Sentio / blockmachine / dRPC / Tenderly.

## 3. Лимиты публичных тарифов (rps, getLogs: диапазон и адреса, архив, пачки)

### Takeaway
По getLogs без ключа лучшие (своя проба): **blockmachine (до 10 000 блоков, 20 адресов OK), thirdweb (1 000+ блоков, 20 адресов), Tenderly (1 000+ блоков; потолок 20 000 результатов), BlockPI новый (до 5 000 блоков), nodeflare (1 000+), Pocket (до 10 000 блоков, но ≤ 10 адресов на части бэкендов)**. Узкие: PublicNode ≤ 10 адресов, Blast ≤ 10 блоков, Nodies ≤ 50 блоков, 1RPC ≤ 50 блоков, dRPC ≤ 100 блоков, Sentio ≤ 100 блоков, Tatum ≤ 100, blockvectra ≤ 100. ZAN — getLogs закрыт.

### Cited Findings
Своя проба 17.12 (Mac); «20a» = 20 адресов (USDC, WETH, Aerodrome-пулы и т. п.), окна у головы − 5:

| URL | 11 бл × 20 адр | 51 × 20 | 101 × 20 | 1001 × 1 | 10001 × 1 | архив −500k |
|---|---|---|---|---|---|---|
| base-rpc.publicnode.com | 403 «A maximum of 10 addresses is allowed» | то же | то же | OK | «exceeds max results 20000» | OK |
| base.gateway.tenderly.co | OK | OK | OK | OK | «more than 20000 results» | OK |
| base.drpc.org | OK | OK | OK | 400 «ranges over 100 blocks are not supported on free plan» (код 35) | то же | OK |
| base-mainnet.public.blastapi.io | 400 «up to a 10 block range» | — | — | — | — | OK |
| base-public.nodies.app | OK | «maximum allowed is 50 blocks» | — | — | — | OK |
| public.1rpc.io/base | 429 (разово) | OK | «limited to 0 - 50 blocks range» | — | — | OK |
| base.public.blockpi.network | OK | OK | OK | OK | «limited to 5000 block range» | OK |
| 8453.rpc.thirdweb.com | OK | OK | OK | OK | «Log response size exceeded» | OK |
| base.api.pocket.network | OK | на одном запросе «exceeds the maximum of 10 addresses», на другом OK | OK | OK | «block range exceeds maximum 10000» | OK |
| base.rpc.sentio.xyz | OK | OK | 429 «public eth_getLogs is limited to 100 blocks» | — | — | OK |
| rpc-base.blockmachine.io | OK | OK | OK | OK | «max_blocks 10000» (10001 запрошено) | **нет** |
| rpc.nodeflare.app/base/public | OK | OK | OK | OK | обрыв ответа (52 МБ) | OK |
| base-rpc.blockreq.com | OK | OK | OK | OK | «only serves recent blocks (last 1024)» | нет |
| rpc.baseazul.dev | OK | OK | OK | «more than 2000 results»; потолок 1 000 блоков | — | OK |
| rpc.degenprotocol.io/base | 502 разово | OK | OK | «more than 2000 results» | 502 | OK |
| base.daybreak-rpc.network | OK | OK | OK | «max results 5000» | «max block range 2000» | нет |
| base-mainnet.gateway.tatum.io | OK | OK | OK | «over limit of 100» | 429 | нет |
| api.blockvectra.com | invalid_params (массив адресов не принят) | — | — | «exceeds 100 blocks» | — | нет |
| xrpc.cl/base | 503 «backend base node currently syncing and fallbacks busy» | — | — | — | — | OK |
| api.zan.top/base-mainnet | 403 «eth_getLogs is not available for unregistered accounts»; 429 «cu limit exceeded» | — | — | — | — | OK |
| mainnet.base.org | 429 «request limit reached» сразу | — | — | — | — | OK |

Документированное:
- dRPC Free: 25 RPS, 50 M CU / 30 дней, минимум 10 CU за метод, таймаут 2 с, лог до 10 000 записей, пачка ≤ 3, фильтры выключены; «на части сетей свои лимиты» — [dRPC rate limiting](https://drpc.org/docs/howitworks/ratelimiting); тариф Free «Only Public Nodes», ≈2.5 M запросов/мес — [dRPC pricing](https://drpc.org/pricing). Бесключевой `base.drpc.org` — это ещё более строгая ступень: getLogs ≤ 100 блоков (Chainstack на Ethereum: тоже 100, код 35) — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- PublicNode: числовых лимитов на клиента не публикует; превышение — 429; широкие getLogs у головы работают, старые диапазоны — «Archive requests require a personal token» (тест на Ethereum, 2026) — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/); [OnFinality: publicnode rate limit](https://www.onfinality.io/en/rpc-assistant/publicnode-rate-limit). На Base мы видим ≤ 10 адресов и потолок 20 000 результатов.
- 1RPC: публичный уровень 200 запросов/день, бесплатный ключ Starter — 1 000; getLogs 50 блоков; WS — 400 — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/). (200/день для нас = непригодно для потока.)
- Tatum без ключа: 429 после ≈ 5 запросов/мин в тесте, getLogs > 100 блоков отказ — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/).
- Tenderly: лимиты публичной точки на доступных страницах не названы; тарифы зависят от плана — [Tenderly RPC reference](https://docs.tenderly.co/node/rpc-reference); [Tenderly pricing](https://docs-api.tenderly.co/node/pricing).
- OnFinality публикует отдельную страницу публичных лимитов — [OnFinality public rate limits](https://documentation.onfinality.io/support/public-rate-limits) (не прочитана; по факту Base public — 429 сразу).

### Inferences
- Для дочитки пулов движка (≈ 160 адресов, окно ≤ 15 блоков) самые ёмкие на один запрос: **Tenderly, thirdweb, BlockPI (новый хост), blockmachine, nodeflare, blockreq, baseazul, Sentio, dRPC** — все приняли 20 адресов; узнать их потолок по адресам (50 / 100 / 160) нужно пробой с сервера. Это может снять главный узкий порог — publicnode с его 10 адресами (16 запросов/с).
- Pocket — децентрализованная сеть с разными бэкендами: лимит адресов «плавает» (10 на части узлов) — использовать только с дроблением по 10.
- Для архива / холодных чтений годятся почти все (кроме blockmachine, blockreq, daybreak, tatum, blockvectra).

### Gaps
- rps-лимиты на IP у PublicNode, Tenderly public, Sentio, blockmachine, thirdweb, BlockPI public, Nodies public не документированы (не нашёл); нужна замерная проба с сервера (429 за N запросов/с).
- Потолок числа адресов в getLogs у Tenderly / thirdweb / BlockPI / blockmachine / Sentio / dRPC — не проверял выше 20.
- Документация BlockPI, Nodies, thirdweb, Sentio по публичному уровню — не читал (лимит вызовов исследования).

## 4. Изменения у провайдеров в 2025–2026

### Takeaway
Подтверждено: Lava закрыл Base (410, переход на «incentivized chains»); LlamaRPC, MeowRPC, Omniatech фактически мертвы; BlockPI переехал на хост `*.public.blockpi.network` (старый требует ключ); Pokt публичный шлюз — `base.api.pocket.network` (старый `gateway.pokt.network` не отвечает), WS Pokt требует оплату (402); ZAN закрыл getLogs для незарегистрированных; 1RPC — 200 запросов/день на публичном уровне.

### Cited Findings
- Lava: публичные точки остаются только для поощряемых сетей — [Lava blog](https://lavanet.xyz/blog/realigning-our-rpc-infrastructure); `base.lava.build` → 410 «This endpoint has been discontinued» (своя проба 17.12).
- LlamaRPC 525 на всех вызовах (Chainstack, 02.12.2026, Ethereum) — [Chainstack](https://chainstack.com/learn/compare/free-ethereum-rpc/); на Base то же (своя проба).
- Новые хосты BlockPI / 1RPC / Pokt в текущем DefiLlama — [DefiLlama extraRpcs.js](https://github.com/DefiLlama/chainlist/blob/main/constants/extraRpcs.js).
- Ankr прошёл чистку списка сетей 15.09.2026 (не наш случай, Ankr исключён) — [Ankr changelog](https://www.ankr.com/docs/changelog/chain-list-cleanup-2026-09-15/).

### Inferences
- Рынок бесключевых WSS для Base сжался до PublicNode + (Tenderly, dRPC — с ограничениями на облачные IP) + новые мелкие (Sentio, blockmachine, blockreq). Нативного (Coinbase) WSS нет: `wss://mainnet.base.org` — 405.

### Gaps
- Дата запуска публичного Nodies (`base-public.nodies.app`) и его документированные лимиты — не нашёл.
- Официальных анонсов о закрытии MeowRPC, Omniatech, LlamaNodes не нашёл — вывод только по живой пробе.
