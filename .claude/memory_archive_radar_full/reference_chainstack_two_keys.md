---
name: reference-chainstack-two-keys
description: "le-base Chainstack: #1 и старый #2 выжжены (≈48 ч каждый при ≈17 выз/с); 02.11 #2 = новый ключ под потолком RPC_BUDGET 90k/сут, WS Chainstack выключен"
metadata:
  type: reference
---

le-base: `RPC_CHAINSTACK` (#1, квота кончилась 29.10, сброс ≈19.11) и `RPC_CHAINSTACK_2` (с 02.11 08:02 — НОВЫЙ ключ владельца; старый #2 выжег квоту 30.10 19:26 → 01.11 19:49, сброс ≈11.11, лежит в `/opt/le-base/.env.bak.20261102_080154_pre_RPCB`). Ключи только в серверном .env.
CSK (`services/chainstack_failover`): на старте #1 в квоте → все HTTP-пулы на #2; на ходу сторож 60 с, раз в 30 мин проверяет #1 и возвращается.
С 02.11: потолок `RPC_BUDGET_DAILY` cs#1/cs#2 = 90 000 вызовов/сут UTC (после 80% — только отправка tx), `CHAINSTACK_WS_ENABLED=0` (WS-уведомления в той же квоте RU, счётчик их не видит) → [[project-rpc-budget-2026-11-02]].
