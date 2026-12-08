---
name: project-ohio-shared-multitenant-server
description: "Ohio c6i.large is NOT dedicated to radar — it hosts ~13 unrelated projects; radar's own footprint is small"
metadata: 
  node_type: memory
  type: project
  originSessionId: a0422796-afdf-4e4f-a93d-9b459d970a79
  modified: 2026-08-12T21:00:08.283Z
---

🔴 **УСТАРЕЛО 26.09.2026:** все проекты, кроме движка, переехали на Hetzner (`bezpeka/.claude/HETZNER-ДЕПЛОЙ.md`, 04–05.09), на Ohio остановлены. На Ohio работает только radar (+ ненужные postgresql@14 с базами переехавших и nginx с мёртвым дашбордом lefl). Смена инстанса (S25) = перенос ТОЛЬКО движка; x86→Graviton = новый инстанс, не resize.

Проверено 2026-08-12 через SSH + `ps aux`/`systemctl`/`du -sh /opt/*`: сервер Ohio (`i-06f2a60a1c81b4a41`, c6i.large, 2 vCPU/4GB, $67/мес) — это **общий хост**, не выделенный под radar. На нём одновременно крутятся 13 проектов в `/opt/`: radar (1.9G), radar-dashboard (621M), amoria (479M, node backend+admin via PM2), cogenta (258M, Express API + Payload CMS/Next.js), leadshub (229M, 2 systemd-сервиса), tvliq (184M), linkedin-bot (153M), fifa (83M, python server), email-builder (33M), avera (16M), + chain_radar/intent_monitor/megaeth_monitor (мелкие). nginx реверс-проксирует несколько доменов, PM2 управляет node-сервисами отдельно от systemd.

Собственный footprint radar.service на снапшоте: ~304MB RSS (7.8% mem), ~34.5% одного ядра sustained (main.py) — скромно относительно всего бокса. Load average на момент проверки 0.79-0.86 на 2 ядра (~40% утилизации), диск 77% (11G/15G), memory available 2.3G из 3.7G, своп 116Mi тронут но не активно свопит.

**Why:** пользователь спросил "зачем нам такой мощный дорогой сервер" думая что это только под radar — на самом деле стоимость размазана по 13 проектам, radar не единственный (и не главный) потребитель.

**How to apply:** нельзя рекомендовать downgrade инстанса как "решение для radar" — понижение vCPU/RAM ударит по amoria/leadshub/cogenta/email-builder и другим продакшн-сервисам с реальными пользователями, не только по radar. Если пользователь хочет сэкономить именно на radar, сам radar уже дёшев (300MB/0.35 vCPU) — экономия должна рассматриваться на уровне всего бокса (сможет ли ВСЕ 13 проектов ужаться в меньший инстанс), это отдельный инфраструктурный вопрос, не relate к radar напрямую. См. [[reference-ohio-deploy]] для деталей деплоя radar на этом сервере.

## Update 2026-08-12: пользователь выбрал держать только avera+cogenta+radar

Остальное (amoria, fifa, leadshub-main, leadshub-subscription, email-builder, radar-arb, radar-dashboard, chain_radar/intent_monitor cron) — **остановлено и disabled** (не удалено, только на диске, не автозапустится после ребута). RAM used упал с 1.0Gi до 806Mi.

Заодно нашли и исправили реальный баг: **`avera` в PM2 крашилась 76 раз за 5 часов** из-за того, что `ecosystem.config.js` содержал `instances: 1` без явного `exec_mode` — PM2 в такой ситуации по умолчанию включает `cluster_mode` (не `fork`), даже при одном инстансе. Добавили `exec_mode: 'fork'` в конфиг, пересоздали процесс → restarts=0, память упала с 63MB до ~12-55MB (ушёл IPC-канал кластера).

Также нашли **`radar-arb.service`** (Cross-Pool Arbitrage Engine) в бесконечном restart-loop — файл `/opt/radar/cross_pool_arb/main.py` вообще не существовал, systemd пытался перезапускать его каждую секунду навечно (был `enabled`, пережил бы ребут). Согласуется с [[project-cross-pool-arb-no-edge]] (арб-edge нет). Остановлен и disabled.

И **`radar-dashboard.service`** оказался упавшим ещё месяц назад (6 июля) — дашборд `lefl.duckdns.org` формально отдаёт 301 через nginx, но порт 8080 никто не слушает, реально не работает. Пользователь не просил чинить, просто отключили (и так уже не работал).

**Why:** экономии на AWS-счёте это НЕ дало (см. [[project-ohio-egress-cost-breakdown-2026-08-12]]) — инстанс биллится по часам вне зависимости от нагрузки, а egress-трафик весь генерирует сам radar, не эти сервисы. Эффект чисто в свободной RAM.
