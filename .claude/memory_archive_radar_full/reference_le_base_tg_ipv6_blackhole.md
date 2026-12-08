---
name: reference-le-base-tg-ipv6-blackhole
description: "le-base (Lightsail, dualstack): ~8% IPv6-connect к api.telegram.org висят → задержки команд TG 10–35 с; v4 0 сбоев; RPC-хосты по v6 чистые (14.10)"
metadata:
  node_type: memory
  type: reference
  originSessionId: b59cdaf0-5afc-4bef-b6a9-0963c6d18b5c
  modified: 2026-10-14T11:04:28.098Z
---

14.10.2026 замер на `le-base`: TCP connect к `api.telegram.org` по IPv6 — 7/86 таймаутов (2 мин), по IPv4 — 0/86 (p50 82 мс).
`requests` (tg/bot.py `_get_updates` timeout=35, tg/notifier.py `_send_raw` timeout=10) пробует AAAA первым и без happy-eyeballs
ждёт полный таймаут → один `requests.get` занял 35.6 с. curl этого не показывает (happy-eyeballs).
RPC-хосты с AAAA (thirdweb, blockreq, publicnode, drpc, ankr, mainnet.base.org) по v6 — 0 сбоев за 90 с.
Moonwell к этому не причастен: CPU инстанса 15→19% (среднее за час), burst 99–100%; обработчики /status 60–85 мс, /morpho 200–250 мс, /moonwell ≈0.
✅ Вылечено 14.10 11:54 UTC кодом `fc201679`: `tg/tg_http.py` (Telegram только v4, keep-alive, connect 5 с), откат `TELEGRAM_FORCE_IPV4=0`. /etc/gai.conf не трогали — RPC остаётся dualstack.
См. [[project-moonwell-mw0-plan-2026-10-12]].
