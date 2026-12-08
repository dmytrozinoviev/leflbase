---
name: project-base-sequencer-location
description: "Base sequencer/P2P-инфраструктура физически в AWS us-east-1 (не us-east-2 Ohio, где наш текущий Arbitrum-сервер) — разведка 2026-08-04"
metadata: 
  node_type: memory
  type: project
  originSessionId: ce35c9cf-5b54-4424-bfac-f464fee9f3ea
  modified: 2026-08-04T15:25:34.038Z
---

Разведка расположения Base sequencer (`le-base/docs/SEQUENCER_LOCATION_BASE_2026-08-04.md`,
скрипт `le-base/research/sequencer_location/base_sequencer_location.py`) —
повторили методологию `18_SEQUENCER_LOCATION_AUDIT_2026-03-30.md` (Arbitrum),
адаптировав под то, что реально доступно на Base.

**Ключевой факт:** все 5 официальных P2P bootnode'ов Base (из `base/node`
репо, ENR-декод) физически в **AWS us-east-1 (N. Virginia)** — подтверждено
whois+rDNS (`compute-1.amazonaws.com` суффикс). Независимый кросс-чек:
сторонний low-latency BDN bloXroute (Flashblocks-стрим) тоже в us-east-1
(ALB так и называется, `...us-east-1.elb.amazonaws.com`). Два независимых
источника согласуются.

**Отличие от Arbitrum (важно):**
1. Регион другой — us-east-1, не us-east-2 (Ohio). Наш текущий прод-сервер
   ([[reference_ohio_deploy]], OHIO.md) НЕ colocated с Base — TCP-connect RTT
   Ohio→Base-bootnode'ы **~9.4–10.0ms** (замерено с прод-сервера), это
   inter-region latency, на порядок хуже sub-2ms same-AZ, что дал переезд в
   Ohio для Arbitrum.
2. У Base **нет** известного прямого (не-Cloudflare) HTTP-эндпоинта для
   `eth_sendRawTransaction` — в отличие от `arb1-sequencer.arbitrum.io`
   (прямые AWS IP в обход CDN). Проверено на 8+ поддоменах base.org
   (включая `mainnet-sequencer.base.org`, канонический sequencer-intake URL
   из `RETH_SEQUENCER_HTTP`) — все целиком за Cloudflare. Значит "переезд
   рядом" даёт короткий CF-PoP→origin хоп, не полный bypass.
3. Detection-side эквивалент sequencer `/feed`: свой P2P-пир к тем же 5
   bootnode'ам (op-node/reth, `BASE_NODE_P2P_BOOTNODES`) получает unsafe-блоки
   через libp2p gossipsub за миллисекунды. Плюс официальная фича **Base
   Flashblocks** — 200ms суб-блочные preconfirmations, WebSocket
   (`eth_subscribe`), задокументированный API (в отличие от недокументированного
   `/feed` на Arbitrum) — доступен и через сторонних провайдеров (QuickNode,
   Chainstack, bloXroute), и через официальный `base/flashblocks-websocket-proxy`.

**Подтверждено эмпирически 2026-08-04:** одноразовый t3.micro поднят в
`us-east-1` (default AZ, через AWS CLI — IAM-юзер `ec2-temp-test`, доступ
настроен локально через `aws configure`, не через чат), TCP-connect до всех
5 bootnode дал **sub-1ms** (0.47–1.00ms avg) — на порядок лучше 9.4–10ms из
Ohio, подтверждает гипотезу реальным замером. Инстанс терминирован сразу
после теста. Результат внесён в §3.3 `SEQUENCER_LOCATION_BASE_2026-08-04.md`.

**Не определено (следующий шаг, низкий приоритет):** конкретная оптимальная
AZ внутри us-east-1 — AWS AZ-имена рандомизированы по аккаунту, whois не
выдаёт AZ. План: тестовые t3.micro в нескольких us-east-1 AZ (по AZ ID),
TCP-connect RTT до 5 bootnode-IP с каждой, выбрать минимальный. Раз регион
уже даёт sub-1ms, выигрыш от AZ-подбора маргинален — делать только перед
самим прод-деплоем, не блокирует текущую работу.

**Решение по порядку работы 2026-08-04:** [[project-le-base-dev-order-2026-08-04]]
— сначала движок локально, сервер+P2P-пир в us-east-1 поднимаем позже.

**Как применять:** при планировании деплоя `le-base` — новый сервер должен
быть в **us-east-1**, не переиспользование Ohio. Bootnode IP для тестов:
`3.231.138.188, 184.72.129.189, 3.220.145.177, 3.231.11.52, 54.198.153.150`
(порт 9222 TCP, отвечает на SYN, ICMP заблокирован SG).
