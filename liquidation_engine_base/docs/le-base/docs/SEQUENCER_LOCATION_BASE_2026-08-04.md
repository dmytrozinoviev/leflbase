# Base — разведка физического расположения sequencer (2026-08-04)

> **Зачем этот документ.** На Arbitrum разведка расположения sequencer
> (`liquidation_engine_v2/docs/legacy/.../18_SEQUENCER_LOCATION_AUDIT_2026-03-30.md`)
> дала прямое конкурентное преимущество: sequencer оказался в AWS `us-east-2b`
> (Ohio), мы переехали туда же — RTT до sequencer упал со 143–150ms (Vultr NYC)
> до **~2ms**. Прежде чем разворачивать `le-base/` (движок под Base, приоритет
> подтверждён в `PRECHECK_BASE_2026-08-03.md`), нужно было повторить ту же
> разведку для Base — **где физически сидит инфраструктура Base sequencer, и
> какой сервер (существующий Ohio или новый) ставить рядом.**
>
> Метод и сырые данные воспроизводимы: `research/sequencer_location/
> base_sequencer_location.py`, результат — `research/data/
> base_sequencer_location_results.json` (+ `base_sequencer_location_run.log` —
> реальный вывод прогона **с прод-сервера Ohio**, не из sandbox).

---

## Итог одной строкой

Официальная P2P-инфраструктура Base (5/5 bootnode'ов из `base/node` репо) и
независимый сторонний low-latency провайдер (bloXroute Flashblocks BDN) — оба
физически в **AWS `us-east-1` (N. Virginia)**, НЕ в `us-east-2` (Ohio), где
стоит наш текущий сервер под Arbitrum. Это **другой регион** — прямого
"бесплатного" переиспользования Ohio-сервера для sequencer-близости на Base
нет. В отличие от Arbitrum, у Base **нет публично известного прямого
(не-Cloudflare) HTTP-эндпоинта** для отправки TX — весь HTTP-путь, включая
специализированный `mainnet-sequencer.base.org`, идёт через Cloudflare.
Практический путь к low-latency на Base — не "обойти CDN", а (1) физически
встать в `us-east-1`, (2) поднять свой P2P-пир к тем же bootnode'ам для
детекции unsafe-блоков за миллисекунды (аналог sequencer `/feed` на Arbitrum),
и (3) использовать Flashblocks (200ms суб-блоки, официальная фича Base) как
дополнительный сигнал раннего обнаружения.

---

## 1. Что НЕ сработало (как и должно быть — то же самое было на Arbitrum до находки arb1-sequencer)

### 1.1 Публичные HTTP RPC — целиком за Cloudflare

```
dig mainnet.base.org            → 104.18.40.153, 172.64.147.103   (Cloudflare, AS13335)
dig mainnet-sequencer.base.org  → 104.18.40.153, 172.64.147.103   (ТЕ ЖЕ IP — тот же Cloudflare edge)
dig chain.base.org / bito.base.org / flashblocks.base.org / blobs-mainnet.base.org
                                 → те же два Cloudflare IP
```

TLS-сертификат (`openssl s_client`): `CN=base.org`, SAN
`DNS:base.org, DNS:*.base.org, DNS:*.l3.base.org`, issuer Google Trust
Services — обычный wildcard-сертификат домена, никакого намёка на
`*.internal.io`-паттерн, который на Arbitrum выдал `ue2v2` (us-east-2) в CNAME.

**`mainnet-sequencer.base.org` — это реальный отдельный сервисный эндпоинт**
(упомянут как `RETH_SEQUENCER_HTTP` в официальном `base/node` репо, т.е. это
канонический sequencer-intake URL для нод), но он **тоже полностью за
Cloudflare** — в отличие от `arb1-sequencer.arbitrum.io`, у которого A-записи
были прямыми AWS IP в обход CDN. Проверка методом (то же, что на Arbitrum):

```
POST https://mainnet-sequencer.base.org  eth_sendRawTransaction(0xdeadbeef)
→ {"error":{"code":-32602,"message":"rlp: value size exceeds available input length"}}
   (метод существует, TX отклонён из-за невалидного RLP — НЕ "method not found")

POST https://mainnet-sequencer.base.org  eth_blockNumber
→ {"error":{"code":-32601,"message":"rpc method is not allowed"}}
   (read-методы заблокированы — тот же паттерн write-only intake, что у arb1-sequencer)
```

Вывод: `mainnet-sequencer.base.org` архитектурно — прямой аналог
`arb1-sequencer.arbitrum.io` (write-only intake для sendRawTransaction), но
**без AWS-IP-бэкдора в обход Cloudflare**. Coinbase закрыл этот путь Cloudflare
для всех публичных поддоменов без исключения (проверено на 8 разных
поддоменах — ни один не отдал не-Cloudflare/не-Vercel IP).

### 1.2 Certificate Transparency разведка (аналог dig-перебора на Arbitrum)

Через `certspotter.com` API (CT-логи, публичные, бесплатные) подняты все
сертификаты, когда-либо выпущенные на `*.base.org` — 30+ поддоменов, включая
непубличные на первый взгляд (`batches.base.org`, `blobs-mainnet.base.org`,
`mainnet-reth-archive-snapshots.base.org`, `flashblocks.base.org`,
`bito.base.org`, `vibes.base.org`). Все они либо за Cloudflare, либо за Vercel
(`batches.base.org`, `flashblocks-demo.base.org`) — ни один не дал прямой AWS
IP. Это ожидаемо (Coinbase — крупная регулируемая компания, Cloudflare везде
как WAF/DDoS-защита по умолчанию), но исключает "случайный" bypass, который
сработал на Arbitrum (Offchain Labs в 2026 был менее защищён).

---

## 2. Что сработало: P2P bootnode'ы Base — прямые AWS IP, без прокси

### 2.1 Источник

`base/node` (официальный репозиторий Coinbase, `github.com/base/node`) —
`.env.mainnet` содержит `BASE_NODE_P2P_BOOTNODES` — 5 ENR-записей (Ethereum
Node Records) для P2P discovery/gossip. Это узлы, которые Coinbase держит для
обмена **unsafe-блоками через libp2p gossipsub** — тот же механизм, каким
op-node/reth ноды по всему миру (включая сам sequencer, который тоже сидит в
этой gossip-сети) обмениваются свежесобранными блоками ДО того, как они
попадут в L1 batch. Формально bootnode ≠ sequencer, но это прямая
Coinbase-инфраструктура для того же назначения (низколатентная раздача
блоков), и по духу — прямой аналог того, зачем нужен был sequencer `/feed` на
Arbitrum.

ENR — это RLP+base64url-блоб с подписанным набором key-value полей (`ip`,
`tcp`, `udp`, `secp256k1`, `opstack`). Написан минимальный RLP-декодер на
чистом stdlib (без внешних библиотек — `eth-keys`/`rlp` не нужны для одного
поля `ip`), см. `decode_enr()` в скрипте. Результат — 5 живых IP:

```
3.231.138.188   184.72.129.189   3.220.145.177   3.231.11.52   54.198.153.150
```

### 2.2 Whois / rDNS — все 5 в AWS us-east-1

| IP | rDNS | AWS-регион |
|---|---|---|
| `3.231.138.188` | `ec2-3-231-138-188.compute-1.amazonaws.com` | **us-east-1** |
| `184.72.129.189` | `ec2-184-72-129-189.compute-1.amazonaws.com` | **us-east-1** |
| `3.220.145.177` | `ec2-3-220-145-177.compute-1.amazonaws.com` | **us-east-1** |
| `3.231.11.52` | `ec2-3-231-11-52.compute-1.amazonaws.com` | **us-east-1** |
| `54.198.153.150` | `ec2-54-198-153-150.compute-1.amazonaws.com` | **us-east-1** |

`compute-1.amazonaws.com` — легаси AWS reverse-DNS суффикс, зарезервированный
исторически именно за `us-east-1` (N. Virginia); все остальные регионы (в т.ч.
`us-east-2`) получили новый формат `ec2-A-B-C-D.<region>.compute.amazonaws.com`
с явным именем региона в 2016+. Whois дополнительно подтверждает: все 5 —
`OrgName: Amazon Technologies Inc.` / `Amazon.com, Inc.`, `Country: US`, CIDR
из известных публичных EC2-диапазонов. **5 из 5 независимых bootnode'ов — один
и тот же регион.** Это не совпадение — это осознанный выбор Coinbase.

### 2.3 Независимый кросс-чек: bloXroute Flashblocks BDN

`base.blxrbdn.com` — эндпоинт стороннего провайдера bloXroute для стриминга
Base Flashblocks (`wss://base.blxrbdn.com:5005/ws`, low-latency BDN,
специализируется именно на минимизации задержки до sequencer/preconf-данных
для трейдеров). Резолвится в:

```
base-streamer-alb-237871688.us-east-1.elb.amazonaws.com
  → 3.229.165.76, 52.206.190.69 (оба rDNS: *.compute-1.amazonaws.com → us-east-1)
```

Название ALB **явным текстом содержит `us-east-1`** — bloXroute не скрывает
регион (это публичный AWS Application Load Balancer). Профессиональный
low-latency BDN-провайдер, чей бизнес — быть физически ближе всех к
источнику, независимо выбрал тот же регион, что и официальные bootnode'ы
Coinbase. **Два независимых источника согласуются: `us-east-1`.**

---

## 3. Latency-замеры

### 3.1 Метод

ICMP не годится (AWS security groups почти всегда режут inbound ping от
произвольных хостов — 100% packet loss на всех 5 IP, проверено). Порт `9222`
(P2P TCP) открыт и отвечает на SYN — TCP-connect timing (Python `socket`,
5 попыток на хост) даёт честный RTT без дополнительного оверхеда протокола.

### 3.2 Результат — с прод-сервера Ohio (`us-east-2b`, наш текущий Arbitrum-сервер)

| Bootnode IP | RTT (5 попыток) | avg |
|---|---|---|
| `3.231.138.188` | 9.7 / 9.7 / 9.8 / 9.9 / 9.8 ms | **9.8ms** |
| `184.72.129.189` | 9.2 / 9.3 / 10.7 / 9.3 / 9.6 ms | **9.6ms** |
| `3.220.145.177` | 10.6 / 9.7 / 9.9 / 9.8 / 9.9 ms | **10.0ms** |
| `3.231.11.52` | 9.2 / 10.0 / 9.4 / 9.2 / 9.4 ms | **9.4ms** |
| `54.198.153.150` | 9.3 / 9.2 / 9.7 / 9.4 / 9.3 ms | **9.4ms** |

Стабильно **~9.4–10.0ms** — это честная inter-region latency AWS
`us-east-2` (Ohio) ↔ `us-east-1` (N. Virginia). Хороший показатель для
inter-region (соседние регионы, отличная backbone-связность), но **на порядок
хуже**, чем internal/same-AZ latency, которую мы получили на Arbitrum после
переезда в Ohio (~0.3–2ms, см. `18_SEQUENCER_LOCATION_AUDIT_2026-03-30.md`
§8 — "Broadcast → sequencer (0.3ms RTT)"). Замеры из sandbox-окружения
(другая, невыясненная топология сети) дали 135–270ms — не показательны,
приведены в сыром логе только для полноты, не как ориентир.

**Вывод: Ohio-сервер БЛИЗОК к Base-инфраструктуре (9.4–10ms — не "далеко"),
но НЕ colocated.** Если бы приемлемым порогом было "single-digit-ms", Ohio
формально проходит по нижней границе (9.4ms). Но конкурентное преимущество
Arbitrum строилось на sub-2ms same-AZ latency — воспроизвести его для Base
можно только физическим переездом в `us-east-1`.

### 3.3 Подтверждение: реальный тестовый инстанс в us-east-1 (2026-08-04)

Поднят одноразовый `t3.micro` в `us-east-1` (default VPC/subnet, AWS сам
выбрал AZ — конкретный AZ ID не фиксировался, это была проверка региона, не
AZ-подбор из п.4 ниже), тот же TCP-connect метод (порт 9222, 5 попыток на
хост) прогнан через user-data при старте, результат считан через
`aws ec2 get-console-output --latest`, инстанс сразу потом терминирован
(время жизни — несколько минут, стоимость — доли цента).

| Bootnode IP | RTT (5 попыток) | avg |
|---|---|---|
| `3.231.138.188` | 1.18 / 1.01 / 0.99 / 0.96 / 0.86 ms | **1.00ms** |
| `184.72.129.189` | 0.41 / 0.47 / 0.45 / 0.52 / 0.54 ms | **0.48ms** |
| `3.220.145.177` | 0.89 / 0.85 / 0.93 / 1.05 / 1.08 ms | **0.96ms** |
| `3.231.11.52` | 0.60 / 0.65 / 0.66 / 0.49 / 0.54 ms | **0.59ms** |
| `54.198.153.150` | 0.42 / 0.65 / 0.46 / 0.42 / 0.38 ms | **0.47ms** |

**Sub-1ms до всех 5 bootnode'ов** — на порядок лучше, чем 9.4–10ms из Ohio, и
в том же классе latency, что дал переезд в `us-east-2b` для Arbitrum
(0.3–2ms same-AZ). Это подтверждает гипотезу из §3.2 эмпирически, реальным
инстансом, а не только inter-region теорией. Открытый вопрос — какая именно
AZ (из 6 `use1-az1`…`use1-az6`) даёт минимум внутри региона — этот прогон его
не решает (см. §4).

---

## 4. Чего мы НЕ можем определить без реального инстанса в us-east-1

- **Конкретная AZ.** AWS "AZ names" (`us-east-1a`, `us-east-1b`, ...)
  рандомизированы ПО АККАУНТУ — имя `us-east-1a` в нашем аккаунте физически не
  то же самое, что `us-east-1a` в чужом. Публичный Elastic/EC2 IP по whois не
  выдаёт AZ. Единственный надёжный способ (как и было сделано для Arbitrum,
  где мы знали точную AZ `us-east-2b` из CNAME `ue2v2`) — поднять тестовые
  инстансы в нескольких AZ `us-east-1` (обычно 6: `use1-az1`…`use1-az6` по
  AZ ID) и измерить TCP-connect RTT до всех 5 bootnode-IP с каждой — самая
  быстрая выигрывает. Дешёвая проверка (~$5–10, несколько часов t3.micro),
  но требует реального запуска инстансов — это следующий практический шаг
  перед постоянным деплоем `le-base`. **Частично закрыто 2026-08-04** (см.
  §3.3): один прогон в дефолтной AZ уже подтвердил sub-1ms на уровне региона
  — но прогон по всем 6 AZ ID с выбором минимума ещё не сделан.
- **Точное расположение самого sequencer-процесса** (в отличие от bootnode'ов).
  Bootnode'ы — это, вероятно, но не гарантированно, тот же датацентр/VPC, что
  и сам sequencer (Coinbase логично держит discovery-инфраструктуру рядом со
  своей же core-инфраструктурой) — но это вывод по косвенным признакам
  (согласие 2 независимых источников: официальные bootnode'ы + сторонний BDN),
  не подтверждённый факт с прямым доступом к sequencer-хосту, как было на
  Arbitrum (CNAME `ue2v2` резолвился в сам `arb1-sequencer.arbitrum.io`,
  то есть sequencer intake И регион были доказаны ОДНИМ и тем же DNS-именем).

---

## 5. Практические выводы для деплоя `le-base`

1. **Регион — `us-east-1` (N. Virginia), НЕ `us-east-2` (Ohio).** Текущий
   Ohio-сервер (v3, Arbitrum) НЕ colocated с Base — 9.4–10ms, не sub-1ms.
   Разделять инфраструктуру: Base-движок либо на отдельном инстансе в
   `us-east-1`, либо (если экономика не оправдывает второй сервер) принять
   9.4–10ms как компромисс — это всё ещё кратно лучше, чем типичный путь через
   стороннего RPC-провайдера не в этом регионе.
2. **Broadcast TX: Cloudflare неизбежен.** В отличие от Arbitrum, нет
   известного прямого AWS-эндпоинта для `eth_sendRawTransaction` в обход CDN.
   Практический эффект нашей близости в `us-east-1` — короткий backbone-хоп
   от ближайшего Cloudflare PoP (Ashburn, VA — физически рядом с `us-east-1`)
   до origin, а не полный bypass CDN. Ожидаемо всё равно быстрее, чем сейчас
   (провайдер вроде Alchemy/QuickNode добавляет свой собственный relay-хоп
   поверх), но не даст ~1-2ms уровня, который сработал на Arbitrum через
   `arb1-sequencer.arbitrum.io`.
3. **Detection: свой P2P-пир — главный источник преимущества.** Поднять
   `op-node`/`reth` (по инструкции `base/node`), передать
   `BASE_NODE_P2P_BOOTNODES` (те же 5 ENR) — сервер в `us-east-1` начнёт
   получать unsafe-блоки через gossipsub за миллисекунды после их сборки
   sequencer'ом, минуя любого RPC-провайдера-посредника. Это прямой аналог
   `/feed`-стратегии с Arbitrum-аудита (§4, `arb1-sequencer.arbitrum.io/feed`) —
   там это было гипотетическое улучшение, здесь есть официальная, документированная
   Coinbase инфраструктура именно для этого назначения.
4. **Flashblocks — дополнительный, уже готовый сигнал.** 200ms суб-блочные
   preconfirmations, официальная фича Base (совместно с Flashbots), доступны
   по WebSocket (`eth_subscribe`) через сторонних провайдеров (QuickNode,
   Chainstack, bloXroute) ИЛИ напрямую подняв свой `flashblocks-websocket-proxy`
   (`github.com/base/flashblocks-websocket-proxy`, официальный репозиторий
   Base) рядом со своей нодой. При колокации в `us-east-1` это даёт
   практически то же самое конкурентное окно, что sequencer feed на Arbitrum —
   но, в отличие от Arbitrum-версии (`/feed`, недокументированный сырой поток
   блоков), Flashblocks — официально поддерживаемый, документированный API.
5. **Следующий шаг (не сделан в рамках этой разведки):** тестовые инстансы в
   4-6 AZ `us-east-1`, TCP-connect до 5 bootnode-IP с каждой, выбор AZ с
   минимальным RTT — по методу, аналогичному тому, как для Arbitrum была
   выбрана `us-east-2b` (CNAME дал точную AZ сразу; для Base придётся
   измерять эмпирически, готового CNAME-подсказки нет).

---

## 6. Сырые данные

- Скрипт (воспроизводимый, stdlib-only): `research/sequencer_location/base_sequencer_location.py`
- JSON-результат (прогон с прод-сервера Ohio, 2026-08-04): `research/data/base_sequencer_location_results.json`
- Полный текстовый вывод прогона: `research/data/base_sequencer_location_run.log`
