---
name: project-le-base-c1-c2-c4-fixes-2026-08-14
description: "le-base 2026-08-14 — C1 (type-2 газ + profit-tip) и C2 (confirm на платном RPC вне event loop) закрыты; C3 отложен решением, C4 замерен косвенно (цикл ≈16-20s вместо 5s)"
metadata: 
  node_type: memory
  type: project
  originSessionId: cb9230cc-2da9-47fb-91cd-f880cddb0c5a
  modified: 2026-08-14T13:08:31.710Z
---

Сессия фиксов C1–C4 по `docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md` (продолжение [[project-le-base-b1-b4-fixes-2026-08-14]]). Коммит `32d9b752`. Тесты: 429 passed, те же 4 baseline-падения.

**C1 ✅** — файр Morpho переведён на EIP-1559 type-2. Ключевое понимание: на Base порядок ВНУТРИ блока/флешблока по priority fee (op-geth), а legacy type-0 списывается по полному gasPrice — поэтому старая модель («gas не даёт приоритета, важна latency», перенос с Arbitrum) держала нашу ставку на потолке ~$2.5/файр и поднять её было нельзя без реальной переплаты на каждой tx. Новая `cache.gas_cache.get_fire_fee_params_wei()`: tip = `GAS_TIP_PROFIT_PCT`(0.15) × est_profit / gas_limit, clamp [0.002 gwei, 50 gwei], maxFee = baseFee×3 + tip. RAW baseFee пишется отдельным `update_base_fee_wei()`, т.к. в `_gas_price_gwei` лежит baseFee×1.15 и headroom иначе множится на headroom. Откат: `GAS_TX_TYPE_2=0`. Aave/Compound-гейты осознанно остались на legacy (протоколы выключены + пресайн требует отдельной работы).

**C2 ✅** — confirm (авторитет файра, fail-CLOSED) снят с бесплатного base.org: цепочка Alchemy(`RPC_RECEIPT`) → base.org → publicnode → Lava, первые 2 эндпоинта. Фолбэк движется ТОЛЬКО по `verdict is None` (RPC error/timeout); решённый вердикт обрывает цепочку — «здорова» нельзя перепроверять на другой ноде, иначе сами себе выдаём разрешение стрелять по здоровой позиции. Вызов ушёл в `asyncio.to_thread` (раньше блокирующий `w3.eth.call` из async-гейта морозил весь event loop на N × 250ms при каскаде).

**C3 ⬜ отложен пользователем.** t3.micro throttled (кредиты 0), но апгрейд = stop/start, а Elastic IP нет → `34.228.31.133` сменился бы. При возврате: c6i.large (~$62/мес против $7.6) **вместе с** EIP.

**C4 🟠 телеметрия готова, прямой замер после деплоя.** Heartbeat `[MORPHO_REFRESH]` теперь печатает `loop=Xs (max; prio/due/adm) | rpc=N in 50s, throttle_wait=Ws`; `rpc_protocol_pool.get_slot_stats()`; `PROTOCOL_POOL_RPS` вынесен в env. **Косвенный замер по живым логам:** `refreshed` упирается в кап 400 почти каждый цикл при спросе 24.5 due/s (hot 59/30s + maint 1450/70s + obs 3320/1800s) → цикл **≈16–20s вместо заявленных 5s**, тир near-liq (5s) не работает вообще. Поправка к самому фиксплану: его абзац про `seed_scoping_map_once()` неверен — это GraphQL к blue-api по HTTP, слоты RPC-пула он не занимает.

**🔴 Найдено попутно (важнее C3):** на сервере `SNIPER_DRY_RUN=false` при коде от 11–12.08 без `inv_lif_wad` (баг B1 живой), контракт `0x36650e1e…` (не v4). Файров за 24ч не было. Пользователь решил сервер не трогать. Плюс юнит без `PYTHONUNBUFFERED` → journald получает логи пачками раз в ~60s с одной меткой времени → форензика по таймстампам журнала на этом сервере невозможна. Детали → VIRGINIA.md.
