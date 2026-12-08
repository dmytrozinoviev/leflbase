---
name: project-le-base-perimeter-extra-2026-10-22
description: le-base 22.10 17:29 PERIMETER_EXTRA LIVE — режим «берём всё» до первых подтверждённых взятий (пыль, новые залоги, газ вне гейта)
metadata:
  type: project
---

22.10.2026 17:29 UTC на le-base выкачен PERIMETER_EXTRA (код c91ae7f8, доки 027c7a2f). Решение владельца: ни одного подтверждённого взятия → брать любую пыль и все залоги, которые можно продать в той же tx; минус только газ.
`.env`: PERIMETER_EXTRA=1, PROFIT_GATE_EXCL_GAS=1, MORPHO_MIN_DEBT_USD=0.01, MORPHO_MIN_PROFIT_USD=0.001, MOONWELL_MIN_DEBT_USD=0, MOONWELL_MIN_PROFIT_USD=0.001, MOONWELL_MIN_PROFIT_ONCHAIN_USD=0.001, MAX_DAILY_LOSS_USD=5, MAX_DAILY_RACE_LOSS_USD=5. Откат: .env.bak.20261022_171510_pre_PE.
Порог прибыли 0.001, а не 0: оценщик при сбое возвращает 0.0 — при пороге 0 гейт пропустил бы сбой.
Пополнять контракт своими USDC (вариант «гашу своими, держу залог» для монет без DEX) владелец ОТКАЗАЛ — не предлагать без нового повода.
Приёмка: scripts/pe_callsim.py (eth_call, подмена price() оракула ценой блока B) — 12/12 ok. Infura из .env прода для проб не брать (429).

**Why:** движки не провалидированы в бою; цель — квитанция, не доход.
**How to apply:** после первых успешных receipt'ов вернуть пороги (MIN_DEBT 10/MIN_PROFIT 0.5, PROFIT_GATE_EXCL_GAS=0). 17:46 PE-FEEDS (d0d59641) LIVE: фиды AERO (OCR2 → SVR_TRANSMIT_ASSETS=cbETH,AERO) и cbLTC/cbHYPE (Dual, cutoff 10 с). JitoSOL/uXRP/VVV без Chainlink-фида — опаздываем на бэкранах раунда.
Связано: [[project-le-base-capital-by-receipts-2026-10-06]], [[reference-le-base-unattended-upgrades-restart]].
