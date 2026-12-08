# Blink Labs — Private Mempool (PENDING activation)

> Статус: **ключ не работает (401)** — ждём ответа от команды.  
> Письмо отправлено: contact@blinklabs.xyz (2026-06-23)

---

## Что это

**Blink Labs** — private mempool / MEV-protection сервис для Arbitrum (и других сетей).  
Сайт: https://blinklabs.xyz  
Docs: https://docs.blinklabs.xyz

Их RPC эндпоинт зеркалирует стандартный JSON-RPC (как Alchemy/QuickNode), но транзакции уходят через **приватный мемпул** — не видны до включения в блок. Для Arbitrum (FIFO sequencer без публичного мемпула) это даёт другую ценность: **приватный канал до sequencer**, потенциально с лучшей латентностью или приоритетом.

---

## Наш ключ

```
https://arb.blinklabs.xyz/v1/a3d65b73782fd5c21822aaa491a1d02e2fd488eff37c7dabba8aac5a4e4765ce
```

Тест 2026-06-23: **HTTP 401** с Ohio (3.21.95.71) и с локального Mac. Ключ либо не активирован, либо нужен IP-вайтлист.

---

## Зачем нам нужен (после активации)

### Broadcast-путь [3] для TX

Текущая схема broadcast (`sniper_broadcast.py`):
```
[EL]  Kairos relay          — PRIMARY (2.3ms RTT, pay-per-success ≥$3)
[1]   arb1-sequencer HTTP   — FALLBACK (3.7ms RTT)
[2]   Alchemy B0XYM HTTP    — FALLBACK (37ms RTT)
```

Blink даёт **приватный канал** `eth_sendRawTransaction` → добавить как [3]:
```
[EL]  Kairos EL
[1]   arb1-sequencer
[2]   Alchemy B0XYM
[3]   Blink Labs          ← NEW после активации
```

Это не меняет приоритет — все пути стартуют параллельно. Blink добавляет ещё один вектор доставки TX до sequencer.

### Потенциальный RPC для чтения

Если они проксируют eth_call/eth_getLogs — можно добавить в cold_pool/logs_pool как ещё одного провайдера (тест покажет getLogs-лимит и latency).

---

## Что спросить при активации

1. Добавить Ohio IP: `3.21.95.71` в вайтлист (если IP-ограничение)
2. Подтвердить поддержку: `eth_sendRawTransaction`, `eth_call`, `eth_getLogs`, `eth_blockNumber`
3. Есть ли SLA / rate limit на TX submission?
4. Отличается ли маршрутизация от Kairos EL? (приоритет, latency до sequencer)

---

## Что делать после активации

1. Запустить `scripts/rpc_stress_test.py` с новым эндпоинтом
2. Проверить: eth_blockNumber, MC×100, getLogs диапазон
3. Если getLogs ✓ → добавить в `rpc_cold_pool._PROVIDER_DEFS` и `rpc_logs_pool._PROVIDER_DEFS`
4. Добавить как broadcast-путь в `workers/sniper_broadcast.py` (`_do_broadcast_aio`)
5. Обновить `docs/RPC_MAP.md` (секция 3 Broadcast + секция 4/5 Cold/Logs pool)
6. Добавить `ARB_RPC_BLINK` в `.env` и `config.py`

---

## Аутентификация (из docs)

```
# Опционально — для установки searcher reputation:
X-Blink-Signature: <подпись payload нашим ETH-ключом>
```

Подписывать тем же ключом что и TX (wallet Ohio `0x5c5bED53d78b7Cb9206684a6d396938508a5ffc0`).
