---
name: RPC Audit 57 — Ankr dead key + killer feature rule
description: Результаты RPC-аудита #57 (2026-04-25): Ankr 401, архитектурные правила execution пути, текущий статус всех эндпоинтов
type: project
originSessionId: 60d8f0cf-6c11-46b1-aec4-27bb1ead83b0
---
## KILLER FEATURE: arb1-sequencer = PRIMARY execution RPC

`arb1-sequencer.arbitrum.io/rpc` — **прямой intake sequencer'а**, Ohio us-east-2b → ~2ms RTT.
Это **главная конкурентная фича**: быстрее любого Alchemy/QuickNode/Infura.

**Правило:** Alchemy (платный) — ТОЛЬКО warm path (WS oracle, HTTP fallback) + pre-checks. В execution broadcast он только fallback. В cold path Alchemy никогда.

**Why:** Alchemy добавляет ~50-200ms latency через свою CDN. Sequencer native = прямое подключение.

**How to apply:** При любом вопросе про execution/TX: sequencer = [1], Alchemy = [2-3], arb1 CDN = [3]. Не менять приоритет.

---

## CRITICAL BUG открытый: Ankr ключ disabled (2026-04-25)

`ARB_RPC_ANKR=https://rpc.ankr.com/arbitrum/570f718...` → 401 "API key disabled".

Эффект: call pool теряет единственный бесплатный провайдер без daily quota (кроме arb1 CDN).
Ankr публичный endpoint (без ключа) не работает — требует auth.

**Фикс:** Зарегистрировать новый ключ на ankr.com/rpc → обновить ARB_RPC_ANKR в .env на Ohio.

---

## Ohio broadcast — актуальная схема (после Audit 15, Fix #4)

3 HTTP + 1 WSS (НЕ 2 HTTP как в старом .env комментарии):
- [1] `RPC_EXEC_PRIMARY` = arb1-sequencer (2ms) — первый, всегда
- [2] `RPC_WARM` = Alchemy XKgG7 — WARM заполняет слот т.к. EXEC_PRECHECK = stateful only
- [3] `RPC_NATIVE` = arb1.arbitrum.io CDN
- [W] `WSS_EXEC` = Alchemy WSS B0XYM

`RPC_EXEC_PRECHECK` — ТОЛЬКО stateful вызовы (getUserAccountData, eth_getTransactionCount), НЕ в broadcast.

---

## arb1-sequencer НЕ поддерживает eth_getTransactionCount

Возвращает -32601 "method not available". Поэтому stateful RPC всегда EXEC_PRECHECK → WARM → (EXEC_PRIMARY как последний fallback — теоретический).

---

## Провайдеры — live статус (2026-04-25)

| Провайдер | Пул | Статус |
|-----------|-----|--------|
| arb1 CDN | both | ✅ |
| **Ankr** | call | **❌ 401 dead** |
| dRPC | logs | ✅ getLogs OK |
| Pocket | both | ✅ |
| publicnode | both | ✅ |
| 1rpc | both | ✅ (медленный) |
| QuickNode `20d4aec` | both | ✅ |
| Infura `2a575e` | both | ✅ |
| Nodereal `f6a618` | both | ✅ |
| Alchemy-cold `5iGly` | both | ✅ |
| Alchemy warm `XKgG7` | hot | ✅ |
| Alchemy precheck `2JkTL` | hot | ✅ |
| Alchemy ws `zRhYf` | warm WS | ✅ |
| Alchemy wss `B0XYM` | hot WSS | ✅ |

**Why:** Эти данные быстро устаревают (ключи меняются). Верифицировать live-тестом перед важными решениями.
