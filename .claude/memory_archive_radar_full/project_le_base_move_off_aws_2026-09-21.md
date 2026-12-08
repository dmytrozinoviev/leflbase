---
name: project-le-base-move-off-aws-2026-09-21
description: "le-base переезд с AWS: любой ДЦ в Ashburn стоит 1-2.3мс от us-east-1 (замерено) — потери скорости нет; Helsinki +117мс исключён; Hetzner US подорожал в 2.5×; ничего ещё не куплено"
metadata:
  type: project
---

Исследование 2026-09-21, полный документ — `Radar/ПЕРЕЕЗД-С-AWS.md` (корень проекта).
Решение НЕ принято, сервер не куплен, движок не перенесён.

🎯 **Главный замеренный факт.** TCP-RTT **с боевого le-base (us-east-1c)** до тест-хостов
кандидатов — это ровно дистанция «AWS us-east-1 ↔ кандидат»:
Oracle `us-ashburn-1` 0.98мс · Linode Washington DC 1.27мс · *Cloudflare IAD 1.72мс* ·
GCP us-east4 2.06мс · **OVH Vint Hill VA 2.12мс** · Hetzner Ashburn 2.28мс ·
Linode/Vultr NJ ~7мс · Hetzner Helsinki ~117мс.
У Vultr и DigitalOcean локаций в Северной Вирджинии нет вовсе.

🔴 **Helsinki исключён структурно:** preconf оттуда 137мс p50 при отсечке
`MORPHO_CONFIRM_PRECONF_TIMEOUT_MS=150`, вся цепочка confirm имеет бюджет 250мс,
а +117мс на броадкаст ≈ 0.6 флешблок-батча (батч бьёт tip целиком →
[[project-le-base-proliv-2026-09-15-tip-ahead-of-unlock]]).

🎯 **Уточнение к [[project-base-sequencer-location]]:** sub-1ms оттуда — это до 5
**P2P-bootnode'ов** (порт 9222), detection-сторона через libp2p. Такого пира у нас нет
(в коде ни `libp2p`, ни `gossipsub`, ни `BASE_NODE_P2P_BOOTNODES`) — детект идёт HTTP-поллингом
через Cloudflare. Реальный горячий путь = **22мс** до `mainnet.base.org` из самого us-east-1,
из них лишь **1.72мс** до edge CF. Привязка к AWS даёт 1.72мс, а не 1мс, и не уникальна.

💰 **Hetzner с 15.06.2026 поднял US-цены ~2.5×** (Ashburn CPX11 $20.49 / CPX21 $37.49 /
CCX13 $50.99) — Ashburn у них больше не дешёвый, Helsinki за €5.99 остался.
Текущий AWS: $7.5 компьют + ~$14 egress = **~$22/мес** за 1GB RAM и burstable CPU
(egress измерен: 254 ГБ/мес). Движок жрёт RSS 238MB, 55 тредов, 6-12% CPU.
Кандидаты: **OVH VPS-1 Vint Hill $4.54/мес** (2 vCore, 4GB, безлимит трафика) ·
**Linode 4GB Washington DC $24/мес** (tier-1, почасовой биллинг) ·
**Oracle us-ashburn-1 $0** (2 OCPU ARM/12GB + 10TB egress, но ARM-колёса, «out of capacity»
в us-east и free tier под горячий кошелёк — нужен PAYG).

**Открыто:** не замерены с самой машины `mainnet-preconf.base.org` (сейчас 28.6мс при
отсечке 150) и Alchemy (34мс p50, возможно сам в AWS). Критерий приёмки в документе:
preconf ≤35мс, base.org ≤30мс. Тест на почасовом инстансе стоит <$1.
