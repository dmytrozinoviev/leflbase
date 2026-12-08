---
name: reference-tenderly-ws-wrong-chain-heads
description: 13.11 09:29 UTC Tenderly WS (base.gateway.tenderly.co) отдал newHeads чужой цепи (№65.56M при Base 56.86M) — ложная голова Denim заморозила oracle_logs ~40 мин; фикс HJ 8f649d60
metadata:
  node_type: memory
  type: reference
  originSessionId: 779542ab-328d-4eb9-a4b1-a0372f2410a0
  modified: 2026-11-13T10:27:45.162Z
---

13.11.2026 09:29:43 UTC после переподключения полоса Denim L1hl на `base.gateway.tenderly.co` получила заголовки
№ 65 558 468+ (реальная голова Base ≈ 56 859 000). `denim_feed._state["head"]` только рос, `t_head` освежал любой
заголовок → `local_head.sealed_head()` отдавал ложную голову как свежую. `oracle_logs_loop` поставил
`last_block` = 65.5M (узел обрезал toBlock и вернул пустой успех) и молча делал `continue` — TG «опрос оракулов
не проходит … стоит 32 мин», в журнале ни ошибок, ни ротаций; признак — `[DENIM] catchup/recheck 655xxxxx`.
Тогда же MW тик-ошибки `unsupported block number` / `InsufficientDataBytes 0 bytes`. Лечение — рестарт (10:23:48).

Фикс HJ `8f649d60`: отброс скачка головы (DENIM_HEAD_MAX_JUMP 300 + 10 блок/с простоя), t_head только при росте,
сброс застрявшей головы через DENIM_HEAD_RESET_SEC 10; сброс last_block впереди головы >150 в oracle_logs/oracle_tx.
HJ2 `89bc2b1e` (10:41): eth_chainId на каждом WS до подписок (Denim, SVR newHeads) — закрыт и край «первый заголовок после рестарта с чужой цепи»; откат WS_CHAIN_ID_CHECK=0.

SNH `d03946c6` (10:59): SVR newHeads берёт головы из Denim (свой WS SVR — только SecondaryRound) — до этого свой newHeads WS на drpc public+zan выжег кредиты zan (~430k сообщ./сут при блоках 0.2 с) и флапал весь день; откат SVR_NH_FROM_DENIM=0. Подписка newHeads на блок 0.2 с — не держать на ключевых/кредитных WS.

**How to apply:** «оракулы стоят» без ошибок в журнале → grep `[DENIM] catchup|recheck` на номера ≠ голове цепи.
Связано: [[reference-le-base-rpc-map]], [[feedback-rpc-silent-truncation]].
