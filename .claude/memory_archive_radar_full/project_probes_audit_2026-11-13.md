---
name: project-probes-audit-2026-11-13
description: "Ревизия всех проб 13.11 — что закрыто, что ждёт решения владельца (AV валидатор; PMAE S05 — ведётся в PMAE), что крутится на Hetzner/Virginia"
metadata:
  node_type: memory
  type: project
  originSessionId: 6bc143a2-ebc5-4660-b985-0c8c73d5fd90
  modified: 2026-11-13T05:44:12.131Z
---

Ревизия 13.11.2026 (коммит `bdd98406`). Владелец: «продолжим позже, что с этим всем делать».

**Ждут решения владельца:**
- **AV (Avalanche Benqi+Aave)** — пакет закрыт, AV4 48 ч разобран (11 ликвидаций, за transmit 2, ничья не решена, мемпула нет). Вход только свой валидатор ≈$16.4k личного капитала → против лестницы. См. [[project-avalanche-deep-2026-11]].
- **PMAE S05 — не проба Radar, ведётся в PMAE** (13.11: остатки `~/research/pmae_s02…s05` на Hetzner сверены SHA-1 157/157 с `PMAE/data/hetzner/` и удалены, диск 49%). Справка: (отдельный проект `~/Documents/Prediction_Market_Arbitrage_Engine`, Polymarket implication F0) — run1 упал 10.11 ≈03:24 UTC на ≈37 ч (AttributeError при закрытии, вероятно стоп по диску). Сырьё 14 ГБ (493 файла) выкачано в `PMAE/data/hetzner/pmae_s05/`, SHA-1 ✓ (`SHA1SUMS_server.txt`), на Hetzner удалено 13.11 — диск pylnist 91% → 51%; PMAE коммит `0585bd2` (STATUS.md). Финальный анализ (`s05_f0_analyze.py`, ≈10 ч CPU на 24 ч данных) и документ `docs/research/f0_density_probe_2026-11.md` НЕ сделаны. Промежуточный 24 ч: $636 нетто «на лучшем уровне», 97% — страта T2 с окном p50 0.2 с (скорее неисполнимо).
- **EB (Ethereum/BSC)** закрыта 08.11: билдеру 98% G.

**Сняты 13.11 (бэкап `~/research/crontab_backup_20261113.txt` на pylnist):** крон W1 С6 (`w1_c6`), крон N3 weekly (Arbitrum Fluid/Dolomite). Данные — `new_directions/r2_windows/w1_denim/data/runs/`, `liquidator_market_analysis/arbitrum/all_lending_2026-10-07/data/n3_weekly/`.

**Что осталось крутиться:** Hetzner — `lec-gnosis` (LIVE) + крон `w1_s8` до 05.12 (снять после); остальные сервисы pylnist не Radar. Virginia — только le-base + Postgres + кроны (credit watch */5, sweep */15, market_watch пн 06:00, keyless) — движку не мешают (отдельные процессы = свой GIL; CPU ср. 23%).

**Why:** чтобы новая сессия не переоткрывала «что с пробами» с нуля.
**How to apply:** при «продолжим с пробами» — начать с этих трёх решений; 05.12 напомнить снять `w1_s8`.
