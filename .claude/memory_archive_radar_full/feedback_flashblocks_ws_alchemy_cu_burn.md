---
name: feedback-flashblocks-ws-alchemy-cu-burn
description: Не включать RPC_FLASHBLOCKS_PRECONF_WS (Alchemy newFlashblocks WS) на le-base — сожгло 27-31M CU/день без функциональной пользы; фикс подтверждён биллингом, но newHeads WS теперь жжёт ~3M CU/день и Alchemy-аккаунт близок к spend-cap $35/мес
metadata: 
  node_type: memory
  type: feedback
  originSessionId: f5041003-f08f-410f-bda0-9e18bcf2f6c6
  modified: 2026-08-15T13:01:01.196Z
---

**Не включать `RPC_FLASHBLOCKS_PRECONF_WS`** (`liquidation_engine_base/services/flashblocks_feed.py`, `flashblocks_ws_worker`) — опциональная Alchemy WS-подписка `eth_subscribe("newFlashblocks")`, стримит полные блоки (весь список tx) с частотой ~200мс.

**Обнаружено:** 2026-08-15, через `alchemy usage timeseries` — Virginia (le-base) сожгла 31.7M CU (13.08) и 27.4M CU (14.08) на websocket-запросах. Причина найдена и подтверждена SSH-логами: воркер был активно подписан (`[FLASHBLOCKS_WS] subscribed to newFlashblocks`), между переподключениями периодически ловил `HTTP 429` от Alchemy.

**Почему это бесполезно:**
- Единственный потребитель сигнала — `sniper_broadcast.py` (регистрирует свои исходящие tx через `register_pending_tx`), единственный читатель результата — Telegram `/status` (счётчик "Наши TX в preconf"). Никакая gate/kill-switch/RBF/gas-escalation логика этот сигнал не использует (проверено grep по всей кодовой базе).
- HTTP-путь (`flashblocks_feed_worker`, `_check_own_tx()`) уже делает ТУ ЖЕ проверку с ТОЙ ЖЕ частотой — poll `pending`-блока каждые 0.2с в armed-режиме, на бесплатном публичном `https://mainnet-preconf.base.org` (дефолт `RPC_FLASHBLOCKS_PRECONF`, никогда не Alchemy). WS давал только push вместо poll — экономия <200мс на чисто диагностической метрике.
- Бесплатной WS-заменой это не закрыть в принципе: `eth_subscribe("newFlashblocks")` не поддерживается на бесплатных нодах (`wss://mainnet-preconf.base.org` → HTTP 405 на upgrade, `wss://base.drpc.org` → "Unsupported subscription", задокументировано в шапке файла, замеры от 2026-08-11) — только платный Alchemy/QuickNode. Но это и не нужно, раз HTTP дублирует функциональность.

**Текущее состояние (2026-08-15):** отключено на Virginia — `RPC_FLASHBLOCKS_PRECONF_WS=` (обнулено) в `/opt/le-base/.env`, `.env` забэкаплен перед правкой (`.env.bak.*_disable_flashblocks_ws`), `le-base` рестартован, подтверждено в логах: `[FLASHBLOCKS_WS] disabled (FLASHBLOCKS_FEED_ENABLED / RPC_FLASHBLOCKS_PRECONF_WS unset)`. Основной HTTP-фид (`[FLASHBLOCKS] feed worker started`) продолжил работать без изменений.

**Why:** ключ в `.env` — платный Alchemy-ключ, живёт только в `.env` (не в git), поэтому риск случайно "восстановить" его копированием старого `.env.bak` или руками при будущей правке реален.

**How to apply:** если видишь `RPC_FLASHBLOCKS_PRECONF_WS` заполненным непустым значением в `.env` (локально или на Virginia) — это баг, не фича; обнулить и не включать снова, если только явно не появится задача, где push-задержка <200мс критична для gate/execution-логики (сейчас такой задачи нет). Не путать с `RPC_FLASHBLOCKS_PRECONF` (без `_WS`) — тот HTTP, бесплатный, обязателен, не трогать.

**Верификация 2026-08-15 через `alchemy usage timeseries --group-by method --app-ids xdkgt0ljalgvat7f`** (app "Base" в Alchemy = le-base): `newFlashblocks` действительно упал до 0 в день фикса (12.08: 5.4M, 13.08: 28.4M, 14.08: 24.7M, 15.08: 0). Фикс подтверждён на уровне биллинга, не только логов.

⚠️ **Новый доминирующий потребитель CU — `newHeads` WS-подписка**: ~3M CU/день даже после отключения flashblocks (598K 12.08 → 2.9M 13.08 → 2.9M 14.08 → 1.7M за первые 13ч 15.08, то есть темп ~3.1M/день). На аккаунте настроен spend-cap $35/мес (`alchemy usage summary` → `usageLimit`), на 15.08 уже потрачено $30.40 (86.86%, biling period 01.08-01.09). При темпе $1.4/день (3.1M CU × $0.45/M) оставшихся $4.60 хватит примерно на 3 дня — до конца periода (01.09, ещё 16 дней) может не хватить. Требует решения: либо снизить частоту/нужность `newHeads`-подписки на Base-приложении, либо поднять cap/перейти на PAYG без лимита, иначе есть риск throttling/блокировки RPC на боевом le-base ближе к концу августа.
