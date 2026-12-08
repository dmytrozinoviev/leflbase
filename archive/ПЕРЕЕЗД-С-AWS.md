# le-base: переезд с AWS — выбор площадки

**Создан:** 2026-09-21
**Статус:** исследование завершено, решение не принято, ничего не куплено и не перенесено.
**Предмет:** перенос `liquidation_engine_base` с EC2 `t3.micro` (`34.228.31.133`, us-east-1c)
на не-AWS площадку **без потери скорости**.
**Связанные документы:** `.claude/VIRGINIA.md` (текущий инстанс), `.claude/OHIO.md`,
`~/Documents/bezpeka/.claude/HETZNER-ДЕПЛОЙ.md` (сервер, с которого начался вопрос).

---

## 1. Короткий ответ

**Переезжать можно. Helsinki — нельзя, Ashburn — можно без потерь.**

Определяющий фактор — не провайдер и не ресурсы, а **география**. Любой ДЦ в районе
Ashburn отстоит от текущей машины на **1–2.3 мс**; Helsinki — на **~117 мс**. Первое
для нашего горячего пути шум, второе ломает его структурно.

Рекомендация по деньгам — **OVHcloud VPS-1, Vint Hill VA, $4.54/мес** (сейчас платим ~$22).
Рекомендация по надёжности — **Akamai/Linode 4 GB, Washington DC, $24/мес**.

---

## 2. Замеры

### 2.1 Латентность RPC: Helsinki против текущей машины

Тёплое keep-alive соединение, `eth_blockNumber`, 12 повторов, p50. Снято 2026-09-21
с `pylnist-prod` (Hetzner hel1) и с боевого `le-base` (EC2 us-east-1c).

| эндпоинт | Virginia (us-east-1c) | Hetzner (hel1) | штраф |
|---|---|---|---|
| `mainnet.base.org` | 22.2 ms | **139.2 ms** | +117 |
| `mainnet-preconf.base.org` | 28.6 ms | **137.0 ms** | +108 |
| `base-rpc.publicnode.com` | 17.0 ms | 50.8 ms | +34 |
| `base.drpc.org` | 32.2 ms | 73.7 ms | +42 |

### 2.2 Сетевая дистанция от боевого инстанса до ДЦ-кандидатов

TCP connect, 10 повторов, p50. Снято с самого `le-base` — это честная дистанция
«кандидат ↔ то место, где мы стоим сейчас».

| Провайдер | Локация | RTT | Тест-хост |
|---|---|---|---|
| Oracle Cloud | `us-ashburn-1` | **0.98 ms** | `objectstorage.us-ashburn-1.oraclecloud.com` |
| Akamai/Linode | Washington DC (=Ashburn) | **1.27 ms** | `speedtest.washington.linode.com` |
| *Cloudflare IAD* | *Ashburn* | *1.72 ms* | *`mainnet.base.org` (172.64.147.103)* |
| Google Cloud | `us-east4` (Ashburn) | 2.06 ms | `us-east4-run.googleapis.com` |
| **OVHcloud** | **Vint Hill, VA** | **2.12 ms** | `proof.ovh.us` (135.148.100.133) |
| Hetzner | Ashburn | 2.28 ms | `ash-speed.hetzner.com` |
| Linode | Newark, NJ | 6.97 ms | `speedtest.newark.linode.com` |
| Vultr | New Jersey | 7.24 ms | `nj-us-ping.vultr.com` |
| Hetzner | Helsinki | ~117 ms | (по факту RPC, см. 2.1) |

### 2.3 Ресурсы движка (для подбора тарифа)

С боевой машины, аптайм процесса 22 мин:
RSS **238 MB**, **55 тредов**, CPU **6–12%** от 2 vCPU.
Трафик за 39 суток: rx 200.4 GB, tx 330.8 GB → **~254 GB egress/мес**.

---

## 3. Почему Helsinki исключён

Весь периметр откалиброван на sub-30ms до us-east-1:

- **`MORPHO_CONFIRM_PRECONF_TIMEOUT_MS = 150`** (`config.py:601`). Из Helsinki preconf
  отвечает за 137 мс p50 (max 147) — вердикт по preconf-состоянию (фикс F1, ради
  которого переделывали confirm после пролива 30/31.08) умирал бы по таймауту почти
  всегда. Остаётся `latest`, где цены ещё нет — ровно та ситуация, из-за которой не
  взяли $5 120.
- **`MORPHO_CONFIRM_TIMEOUT_MS = 250`** на всю цепочку. Один RTT до `base.org` = 139 мс.
  Цепочка `preconf → Alchemy → base.org → publicnode → warm → dRPC` не влезает физически.
- **`FLASHBLOCKS_POLL_ARMED_SEC = 0.2`** — флешблоки идут батчами по 200 мс, ответ
  приходит через 137 мс. Фид по построению отстаёт минимум на батч.
- **Броадкаст.** `workers/sniper_broadcast.py` — параллельная гонка по 6 primary-эндпоинтам,
  все физически в us-east-1. Из разбора 15.09: *«в какой батч попал — определяет время
  прихода, место внутри батча — определяет tip»*. Батч бьёт tip полностью. +117 мс ≈ 0.6
  батча — гарантированный сдвиг на батч назад в apply-блоке, где мы и играем честную
  гонку без Atlas.

Оговорка: момент применения цены детерминирован за 10 с (cutoff Base = 10 с), поэтому
отправку теоретически можно тайминговать заранее. Но это не спасает confirm-цепочку, а
разброс трансатлантического пути в замере — 130–152 мс при ширине окна 200 мс. Пришлось
бы менять надёжный реактивный путь на ставку с джиттером в четверть окна.

---

## 4. 🎯 Побочный вывод: «sub-1ms» относится к P2P-bootnode'ам, а не к нашему горячему пути

Зафиксировать отдельно, потому что это меняет аргументацию «мы обязаны сидеть в AWS».

Замер sub-1ms из `project_base_sequencer_location.md` снят **до 5 P2P-bootnode'ов Base
(порт 9222)** — это detection-сторона через libp2p-пир. Такого пира у нас **нет**: в коде
нет ни `libp2p`, ни `gossipsub`, ни `BASE_NODE_P2P_BOOTNODES`. Детект идёт HTTP-поллингом
`mainnet-preconf.base.org` (`flashblocks_feed`, 200 мс armed) и WS по оракулу — всё через
Cloudflare. То есть sub-1ms сейчас не используется вообще.

Наш реальный путь стоит **22 мс** до `mainnet.base.org`, из которых только **1.72 мс** —
до edge Cloudflare. Остальные ~20 мс — edge→origin→обработка, и они одинаковы для всех,
откуда бы ты ни стрелял. Это согласуется с п.2 той же памяти: прямого не-Cloudflare
эндпоинта под `eth_sendRawTransaction` у Base нет, «переезд рядом» даёт короткий
CF-PoP→origin хоп, а не bypass.

Значит привязка к AWS даёт нам не 1 мс, а 1.72 мс — и она **не уникальна**: Linode
Washington DC даёт 1.27 мс, то есть ближе. Переезд в соседний ДЦ в Ashburn меняет 22 мс
на ~23 мс — 0.5% от окна флешблока в 200 мс.

**Важное свойство замера 2.2:** он снят *с боевого инстанса в AWS us-east-1*, то есть это
ровно дистанция «AWS us-east-1 ↔ кандидат». Поэтому он отвечает и на вопрос про bootnode'ы
тоже: если P2P-пира когда-нибудь поднимем, из Vint Hill до bootnode'ов будет ~2.1 мс
вместо sub-1ms. Хуже, но всё ещё на порядок лучше, чем 9.4–10 мс из Ohio, которые в своё
время сочли неприемлемыми.

---

## 5. Шортлист

### 5.1 OVHcloud VPS-1, Vint Hill VA — **$4.54/мес** ← лучшее по деньгам
2 vCore, 4 GB RAM, 40 GB NVMe, **безлимитный трафик**, 500 Мбит. +2.12 мс.

Сейчас платим $7.5 компьют + ~$14 egress = **~$22/мес** за 1 GB RAM и burstable CPU.
Здесь вчетверо больше памяти за пятую часть цены, а egress перестаёт быть статьёй расхода
(льём ~254 GB/мес). Закрывает риски №1 и №2 из `.claude/VIRGINIA.md` заодно.

Минусы: vCore общие (не выделенные); биллинг помесячный, почасового теста нет — но месяц
стоит $4.54; качество поддержки OVH невысокое.

### 5.2 Akamai/Linode 4 GB, Washington DC — **$24/мес** ← если важнее надёжность
2 vCPU, 4 GB, 80 GB, 4 ТБ трафика. **+1.27 мс — ближайшая из реальных опций**, ближе,
чем edge Cloudflare. Tier-1 сеть, почасовой биллинг (тест стоит центы).
Вариант с **выделенными** ядрами — $36/мес, закрывает урок
`project_cpu_throttle_root_cause.md` наглухо. Цена примерно как сейчас, экономии нет.

### 5.3 Oracle Cloud `us-ashburn-1` — **$0** ← самый быстрый и бесплатный, но с оговорками
Always Free: 2 OCPU Ampere + 12 GB RAM + **10 ТБ egress бесплатно**. +0.98 мс — ближе всех.

Три «но»:
1. Архитектура **ARM (aarch64)** — проверить колёса для `web3`, `eth_abi`, `ckzg`,
   `coincurve`, `cytoolz`. Скорее всего есть manylinux-aarch64, но это надо подтвердить.
2. В us-east хронический «out of host capacity» на A1 — провижининг может занять часы/дни.
3. Free tier под бота с горячим кошельком — плохая идея. Нужен апгрейд до PAYG: Always Free
   ресурсы остаются бесплатными, но исчезает риск реклейма за простой.
   С 15.06.2026 лимит урезан с 4 OCPU/24 GB до 2 OCPU/12 GB.

### 5.4 Hetzner Ashburn — **отпадает по деньгам**
С 15 июня 2026 US-цены подняты примерно в 2.5 раза: CPX11 (2 vCPU, **2 GB**) — $20.49,
CPX21 (3 vCPU, 4 GB) — $37.49, CCX13 — $50.99. Helsinki за €5.99 остался, Ashburn — нет.
Единственный плюс: аккаунт, SSH-ключ и отлаженный процесс деплоя уже есть.

### 5.5 Отброшено
- **Vultr, DigitalOcean** — в Северной Вирджинии локаций нет вовсе; ближайшее NJ/NYC — ~7 мс.
- **Google Cloud us-east4** — 2.06 мс, но egress тарифицируется как у AWS ($0.12/GB),
  экономии нет, а это второй гиперскейлер вместо первого.
- **Бюджетные Ashburn-хостеры** (Sucura, ExtaHost, HostZealot, Caasify, RackNerd) —
  реселлеры/SEO-витрины. Под кошелёк с деньгами не рассматриваем.

---

## 6. 🔴 Что НЕ проверено

Замер в 2.2 — это сетевая дистанция между ДЦ. Он **не покрывает** два эндпоинта, которые
решают исход, потому что их надо мерить с самой машины:

1. **`mainnet-preconf.base.org`** — сейчас 28.6 мс при отсечке
   `MORPHO_CONFIRM_PRECONF_TIMEOUT_MS = 150`. Бюджет тесный, запас надо видеть.
2. **Alchemy** — 34 мс p50, авторитетный по суммам, платный и, возможно, сам в AWS.
   Путь не-AWS→AWS может вести себя иначе, чем AWS→AWS.

Оба обязаны лечь в +1–2 мс по логике §4, но проверяется это только с арендованного
инстанса. У Linode и Oracle почасовой биллинг — поднять, прогнать, погасить: **меньше $1**.
У OVH — $4.54 за месяц.

### Скрипт замера (тот же, которым сняты 2.1 и 2.2)

```python
import json, time, statistics, urllib3
http = urllib3.PoolManager(maxsize=4, retries=False)
body = json.dumps({"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}).encode()
for url in ["https://mainnet.base.org", "https://mainnet-preconf.base.org",
            "https://base-rpc.publicnode.com", "https://base.drpc.org"]:
    ts = []
    for _ in range(12):
        t = time.perf_counter()
        http.request("POST", url, body=body,
                     headers={"content-type": "application/json"}, timeout=5.0)
        ts.append((time.perf_counter() - t) * 1000)
    warm = ts[2:]
    print(f"{url:38s} p50={statistics.median(warm):7.1f}ms "
          f"min={min(warm):7.1f} max={max(warm):7.1f}")
```

Критерий приёмки: `mainnet-preconf.base.org` ≤ 35 мс, `mainnet.base.org` ≤ 30 мс.
Всё, что выше 60 мс — остаёмся в AWS.

---

## 7. Чек-лист переезда (когда площадка выбрана)

1. Инстанс **отдельный**, не подселение. На `pylnist-prod` публичный nginx и четыре чужих
   процесса, а у нас приватные ключи операторов. На Ohio уже однажды rsync занёс туда
   `le-key.pem` — см. `HETZNER-ДЕПЛОЙ.md`, раздел «Что уехало лишнего».
2. Новый SSH-ключ, отдельный от `le-base-key.pem` и от `le-key.pem`.
3. Замер по §6 **до** любого переноса. Не проходит критерий — откат бесплатный.
4. Postgres: дамп `pg_dump --no-owner --no-acl` → накат на новый кластер. Учесть смену
   мажора (на Virginia 14). Финальный дамп снимать **после** остановки движка, иначе
   последние строки теряются молча — урок из `HETZNER-ДЕПЛОЙ.md`.
5. `.env` переносить напрямую старый→новый через pipe, не оседая на ноутбуке.
6. Правила rsync взять из `.claude/VIRGINIA.md` без изменений. 🔴 `cache/` **не исключать** —
   в этом проекте это исходники, а не рантайм; exclude однажды заморозил его на проде.
   Сухой прогон `rsync -avn` перед каждым деплоем обязателен.
7. systemd-юнит `le-base`, `Restart=always`. Проверить автозапуск после ребута.
8. **Движок не должен работать на двух машинах одновременно** — второй экземпляр будет
   слать конкурирующие tx с тех же операторских кошельков (коллизия nonce).
9. После старта: `active`, `NRestarts=0`, 0 traceback, вотчлист перестраивается,
   `confirm_src=` в heartbeat показывает preconf. Учесть, что рестарт обнуляет вотчлист и
   полный цикл набора ≈49 мин.
10. Гасить AWS только после суток нормальной работы. Откат = обратный DNS не нужен
    (движок ничего не обслуживает наружу), достаточно `systemctl start` на старой машине.

---

## 8. Экономика

| | сейчас (AWS) | OVH VPS-1 | Linode 4 GB | Oracle PAYG |
|---|---|---|---|---|
| Компьют | $7.5 | $4.54 | $24 | $0 |
| Egress ~254 GB | ~$14 | $0 | $0 (4 ТБ в тарифе) | $0 (10 ТБ в тарифе) |
| **Итого/мес** | **~$22** | **$4.54** | **$24** | **$0** |
| RAM | 1 GB | 4 GB | 4 GB | 12 GB |
| CPU | 2 vCPU burstable 🔴 | 2 vCore shared | 2 vCPU shared | 2 OCPU ARM |
| Дистанция | — | +2.12 мс | +1.27 мс | +0.98 мс |

---

## Источники

- [Hetzner price adjustment 15.06.2026](https://docs.hetzner.com/general/infrastructure-and-availability/price-adjustment/)
- [Hetzner US price changes / bandwidth](https://adriano.fyi/posts/hetzner-raises-prices-while-significantly-lowering-bandwidth-in-us/)
- [OVHcloud US VPS](https://us.ovhcloud.com/vps/)
- [OVHcloud Vint Hill VA](https://us.ovhcloud.com/press/press-releases/2023/ovhcloud-us-celebrates-five-year-anniversary-of-vint-hill-and-hillsboro-data-centers/)
- [Linode/Akamai pricing](https://bestusavps.com/reviews/linode/)
- [Oracle free tier 2026 changes](https://terminalbytes.com/oracle-cloud-free-tier-changes-2026/)
