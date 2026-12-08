---
name: project-arb-keyed-rpc-probe-2026-11-25
description: "25.11 проба всех ключевых Base RPC (le-base + архив v3) с le-base-44 под arb_engine_base — кто жив, что умеет, план новых ключей"
metadata:
  node_type: memory
  type: project
  originSessionId: 0d7e1201-0cf6-4b20-9fcf-227550fd89fb
  modified: 2026-11-25T07:50:58.002Z
---

Проба 25.11 ≈ 08:00 UTC с le-base-44, фильтр движка (28 адресов), WS newHeads+logs 15 с, HTTP batch10/getLogs 10/100/1000/receipts.

- Полностью годны (HTTP+WS): Infura #2 (= ключ v3), Chainstack #1/#2 (getLogs ≤100, 3M RU/мес — только резерв), dRPC-key #1 (без batch, getLogs ≤100), **BlockPI** (ожил, в le-base в карантине — не используется).
- Только HTTP: BlockReq, GetBlock (lag 3), Thirdweb (медл.), AllThatNode (250 мс, WS 4000) — все в карантине le-base, т.е. свободны.
- Выжжены le-base (429): Infura #1/#3, dRPC #2, Zan. Мертвы: Dwellir ×2 (=ключи v3), NodeReal, Tatum, Alchemy (все 3 ключа).
- Архив v3 новых аккаунтов не даёт: Infura/Dwellir — те же ключи; Chainstack/QuickNode — по-узловые (Arbitrum), нужен новый Base-узел.
- Нагрузка WS-полосы arb: ≈15 увед./с ≈1.3M/сут → постоянная ключевая полоса не влезает в free; годится как аварийная вместо Ankr WS (25.11 Ankr WS упёрся в $0.50).
- Код: `engine/main.py paid_url()` отбрасывает ключевые из feed.ws; `engine/rpc.py` — только бесключевые + Ankr → нужен ключевой ярус.

- ✅ 25.11 08:38 UTC KEY LIVE (831bc4fa, бэкап `/opt/arb-engine/backups/pre_KEY_20261125_083815`): ярус 1 свои ключи arb (infura-a 3606…, drpc-a Ajyh…, alchemy-a VboH… — `.env KEY_*_A`), 2 — карантин le-base (blockpi+WS, blockreq, getblock, ATN, thirdweb), 3 — общие с le-base только HTTP cap 1–2k. WS-порядок alchemy → blockpi → drpc (free: лимит подписок через 30 с) → infura (1008 после HTTP-серии). Три Infura 2a57/645b/3954 = le-base #1/#2/#3 — не свободны. Откат: `feed.keyed.enabled=false` + рестарт.

- 25.11 FREE2 (f9f75697): +9 бесключевых HTTP (baseazul, blockreq-pub, daybreak, sentio, blockpi-pub, pocket, nodies×2, blockvectra); бесключевых WS новых на рынке НЕТ (19 кандидатов мертвы) → WS только ключами. KEY2 (f675655e, 10:14): ключевая полоса вкл 1 с / выкл 10 с → 20% времени, ≈180k уведомл./сут, missing 0 (3 с/30 с хуже: дыры по одной полосе). Таблица — docs/08_KEYED_RPC.md §6. ⏭ сверить расход в кабинетах Alchemy/BlockPI; новые WS-ключи (Tenderly свой узел, QuickNode, GetBlock, Blast, OnFinality).

- 25.11 KEY3 12:15 (336e578b): OnFinality ярус 1 и WS первым (проба 224/224); getblock-2 (e04e…) HTTP. KEY4 12:27 (0beacb3d, рестарт по слову владельца): getblock-ws-1/2 — только WS, последними перед Ankr (логи +2.6/7.5 с). Blast API закрыт (окт. 2025).
- ⏭ **ПРОВЕРКА в следующей сессии (владелец закрыл сессию 25.11 ≈12:30):** окно 25.11 12:27 → сейчас: (1) §19 full_shed — `research/s16/maturity_conv.py` (зрелые ≥ 9 бл., база 49–54%, 08:39–12:20 было 11/12 = 92%) + доля $ маршрутов из `arbs`; (2) ключевые полосы — status.json `keyed`, `feed.key_ws_*`, Ankr `paid_ws_on`; (3) расход ключей в кабинетах Alchemy/BlockPI/OnFinality против `notif_day`. Решение: оставить full_shed или откат `orders.full_shed.enabled=false`.

**Why:** владелец хочет максимально доступный пул RPC в arb; общий IP и аккаунты с le-base = общие лимиты ([[feedback-new-key-is-not-capacity]]).
**How to apply:** ключи для arb — новые аккаунты, не ключи le-base; ключевые — ярус после бесплатных и до Ankr.
