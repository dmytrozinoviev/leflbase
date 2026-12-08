---
name: reference-base-sepolia-providers-denim
description: "Base Sepolia (Denim, 200 мс) 29.10, 6 ч × 3 сервера: publicnode первым в 99% (US-East −22…−25 мс к timestampMs, Hetzner +31), drpc +25 мс и logs 3%, tenderly на блок позади; порядок блока по tip, бэкраны в том же блоке за целью"
metadata:
  type: reference
---

Замер С3 R2 W1 (29.10.2026, 6 ч × Ohio/Virginia/Hetzner, ≈108k блоков на сервер; итог 6 ч: Virginia −25 / Ohio −22 / Hetzner +31 мс p50, publicnode первым 99%, обрывы на Hetzner 1% против ≤0.1% в US-East; тело +80 мс с Hetzner; logs: publicnode 96.5%, tenderly 100% но +178 мс; порядок — по tip, 0.05% исключений; бэкраны чужих тестов — в том же блоке сразу за целью, между собой по tip; полный — `new_directions/r2_windows/w1_denim/reports/s03_2026-10-29_sepolia_probe.md`):
- **publicnode** `wss://base-sepolia-rpc.publicnode.com` — первым в 97–100% блоков: Ohio −24 мс, Virginia −27 мс, Hetzner +38 мс от `timestampMs`; HTTP требует User-Agent (пустой → 403).
- **drpc** `wss://base-sepolia.drpc.org` — +15–20 мс к publicnode; `logs` без фильтра отдаёт ≈3% логов молча ([[feedback-rpc-silent-truncation]]).
- **tenderly** `wss://base-sepolia.gateway.tenderly.co` — +165–180 мс (на блок позади), `timestampMs` в заголовке нет.
- Не работают: blastapi/blockpi (403), nodies (503), `sepolia.base.org` (только HTTP), флешблоки Sepolia закрыты.
- `newPendingTransactions` пуст у всех — мемпула не видно.
- **`timestampMs` — номинальная граница слота: блок публикуется ≈25–35 мс раньше.** Секвенсор в US-East.

**How to apply:** в С4 (миграция le-base на Denim) брать поток с publicnode-подобного узла, не tenderly; задержку считать от `timestampMs` с учётом, что приход раньше него — норма. Mainnet-провайдеры после 05.11 перемерить. Связано: [[project-base-denim-2026-11-05]].
