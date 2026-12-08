---
name: project-multichain-m1-2026-11-30
description: Веха arb_multichain (30.11) — перенос арб-движка Base на другие сети; M1 по документам: аналога validity tx нет, кандидат №1 Unichain, Arbitrum перешёл на PGA; ⏭ M1b пробы RPC
metadata:
  type: project
---

30.11.2026 владелец открыл веху «форк движка на другие сети, переиспользуя ядро» → папка `Radar/arb_multichain/`
(README — этапы M1 механизм включения → M2 деньги ≥ $500/сут → M3 реплей ≥ $15/сут нам → M4 порт; 00 — сводка прошлых
замеров K2/R1/N0 и что переносится; 01 — таблица сетей).
* M1 (по документам 30.11): стоячих условных ордеров как `base_sendRawTransactionValidity` нет нигде. OP Stack
  `eth_sendRawTransactionConditional` (ERC-7796) — разовая проверка при приёме, флаг оператора, не держит tx.
* Unichain — кандидат №1: OP Stack + TEE, порядок по чаевым, flashblocks, защита от ревёрта (opt-in «для приложений», метод не назван).
* Arbitrum: документы — PGA active (раунды 125 мс, блок 250 мс, Timeboost и задержка 200 мс сняты); дату включения не нашли → вердикт Ohio (FCFS) устарел, нужен свой K2.
* Ethereum/BNB — бандлы (промах бесплатен, но цель надо видеть, платим билдеру); Polygon/Avalanche/Flare/Mantle/Monad/HyperEVM ❌ по нашим K2.
**How to apply:** следующий шаг M1b ($0): негодная tx в `base_sendRawTransactionValidity`/`eth_sendRawTransactionConditional` на секвенсеры OP Stack сетей, механизм защиты от ревёрта Unichain, `ms_ordering.py --chain 42161`. Связано: [[project-bid-hole-b30-2026-11-30]], [[feedback-acceptance-by-event-not-timer]].
