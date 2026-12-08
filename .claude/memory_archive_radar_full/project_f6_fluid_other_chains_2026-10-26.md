---
name: project-f6-fluid-other-chains-2026-10-26
description: "F6 26.10 — книга Fluid на других сетях: только Ethereum проходит порог книги (−20% $318k), гейты L1 не проверены; N3 Arbitrum стоит $7–8k"
metadata:
  node_type: memory
  type: project
  originSessionId: 40ff0399-a306-4268-bb1e-cd858e093f4a
  modified: 2026-10-26T05:25:45.563Z
---

Продолжение исследования «протокол вне Aave на Arbitrum» (`liquidator_market_analysis/arbitrum/all_lending_2026-10-07/RESEARCH_PLAN.md` §7.8–7.9).

- **N3 weekly (cron Hetzner, пн; с конца EEST 25.10 — 05:00 UTC):** Fluid Arbitrum «удар −20%» 07.10 $2.1k → 14.10 $8.1k → 19.10 $7.0k → 26.10 $7.6k; порог возврата $100k. Книга стоит, вывод «Arbitrum вне Aave — не рынок» в силе.
- **F6 26.10** (`scripts/f6.sh`, `book_snapshot.py --chain`; адреса Fluid одинаковы на всех сетях): −20% ethereum **$318k** (WBTC $195k, ETH/USDC $82k, золото ≈$27k), base $16k, bsc $9.6k, polygon $5.4k, plasma $2.4k. Порог книги проходит только Ethereum.
- История −20%: ethereum 09.10.25 $1.31M, 29.01 $1.85M → сейчас 17%; base $156k/$78k → 21%. G3 (≥50% от 29.01) не проходит ни одна сеть.
- **G5 Ethereum ❌ (`scripts/eth_fluid_g5.py`, 365 сут):** $680k валовой, **61% билдерам** (`coinbase.transfer`, медиана 52%, крах 01.2026 — 69%), топ-6 серчеров = 88%. **Калибровка крах/кривая −20% на Ethereum ≈ 0.1** (Arbitrum 1.3) → на нынешней книге ≈ $30k валовой / ≈ $10k после билдера на крах. **F6 закрыт: Fluid вне Arbitrum — не рынок.**
- 🔴 Ловушка `is_stable`: доходные стейблы без «USD» в символе (PST ≈$1.14, wstUSR ≈$1.11) роняются ударом. PST завышал ethereum в 2.6×; **wstUSR завышал §7.1 Arbitrum: 29.01 −20% $242k → $93k, 09.10.25 $287k → $225k**; калибровка теперь ≈1.3 (было 0.52–1.0). Добавлены в `STABLES`; пересчёт без RPC — `book_snapshot.py --from <json>`; новую сеть/дату — сначала `scripts/breakdown.py` + `newstables.py`.

**Why:** кривая книги ≠ деньги: на L1 премию съедает аукцион билдеров, а реализованный крах ≈ 10% кривой.
**How to apply:** Fluid (все сети) не предлагать без нового факта (книга Arbitrum −20% ≥ $100k по N3 или смена механики L1). Калибровку книги брать по каждой сети отдельно, не переносить с Arbitrum. Для L1-рынков сразу мерить долю билдера (`trace_transaction` drpc). См. [[project-arbitrum-recheck-2026-10-22]], [[project-market-scan-new-engine-2026-10-08]].
