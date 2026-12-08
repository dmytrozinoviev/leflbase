---
name: project-arbitrum-open-week-2026-11-16
description: "Скан Arbitrum 09–16.11 (неделя краха): Aave Atlas $84.8k, открыто Aave ≈$5.4k + Morpho ≈$3.9k (Morpho без Atlas вовсе); остатки за Atlas на том же залоге ≈$0.5k в 0–5 блоков, ≈$1.8k в 60 с; против $626/30 дн на 22.10"
metadata:
  node_type: memory
  type: project
  originSessionId: 8472cbff-541b-4b78-af00-25014f718060
  modified: 2026-11-16T20:40:28.475Z
---

16.11 владелец спросил: «зря выключили Arbitrum — работали не тем путём?». Скан цепи 7 сут (блоки 522430049–524849249), данные и скрипты — `liquidator_market_analysis/arbitrum/2026-11-16_OPEN_WEEK/`. RPC: Tenderly, arb1, dRPC (лимит 10k блоков), Infura из архива; Nodereal (нет getLogs), Lava (закрыт), Chainstack (ключ мёртв) — не работают.

- Aave: Atlas 257 ликв. / $84.8k премии; открыто ≈$5.4k (после исправления строки без цены); Atlas берёт 1 позицию в 74 из 129 metacall, остальные — 2–8.
- Остатки за Atlas на том же залоге (аналог V6 на Base): 0–5 блоков ≈$0.5k (15.11 01:02–01:03, 14.11 14:02), до 60 с ещё ≈$1.3k (10.11 WETH $961+$90, 15.11 WBTC $244).
- Без Atlas рядом: ARB/USDC $1.9k (11.11), WETH/USDC $256, USDC/USDC $233 — класс cutoff/таймера.
- Morpho Arbitrum: 0 Atlas, открыто ≈$3.9k (WBTC/USDC $1.8k+$1.0k, 14.11), победитель 0x10d1b4a5 на 0.038 gwei, idx 3–52 — слабая конкуренция; в v3 Morpho был выключен с 26.09.
- Главный победитель Aave открытого: 0x44d8fa1e — 20 взятий $2.4k, всегда idx 1 при 10–40 gwei — НЕ Timeboost (проверено), выигрывает моментом прихода.

- 16.11 21:13 UTC на Hetzner: **ARB90** (`~/research/runs/arb90_20261116_2113`, ≈17.11 00:00–01:30) и **FEED72** (`feed72_20261116_2113`, отчёты 22:14 / 06:00 UTC, финал ≈19.11 21:15). План движка — `liquidation_engine_core/docs/ARBITRUM_LIGHT_2026-11-16.md`.
- Timeboost проверен: 0 из 392 квитанций `timeboosted`. RTT секвенсера с Hetzner ≈134 мс (Ohio было ≈2) — для хвостов 0–5 блоков нужен US-хост.
- В v3 путь «metacall в фиде» был (`sequencer_feed.py:918`, `note_feed_metacall`), но флаг `ARB_SVR_UNLOCK_FROM_FEED` по умолчанию false — только тень, одна цель на tx.

**Why:** решение по возврату Arbitrum; прежний вывод «открыто $626/30 дн» сделан в спокойный месяц.
**How to apply:** неделя — крах (13–15.11), не норма; перед решением — 30–90 дн тем же скриптом + Compound/Fluid. Связано: [[project-arbitrum-probation-until-2026-11-30]], [[project-lane-pnl-fact-2026-11-16]].

**17.11 итоги проб (коммит bf160324, ARBITRUM_LIGHT §7.1):**
- ARB90 (90 дн): Aave Atlas $129k; хвосты за Atlas left0/5/240 $1.9k — почти всё W46 (крах), 13 спокойных недель ≈$10.
- **P4 — потолок A1 (HF<1, которые Atlas оставил) за неделю краха = $458 (10 эпизодов), все взяты другими за 0–1 блок; висящих нет.** «Остатки ≈$1.8k» из скана — в основном не хвост за Atlas (WBTC idx 1 после сдвига BTC без разлока).
- Вывод: A1 как самостоятельный путь не окупает движок; живыми остаются M1 (Morpho без Atlas) и no_atlas-класс.
- Заёмщики Aave Arbitrum без RPC: таблица `borrowers` прод-БД v3 в архиве Ohio (188.5k) → `…/OPEN_WEEK/data/aave_arb_borrowers_v3db_census_519612139.json.gz`. Архивный eth_call на Arbitrum: Tenderly, AllThatNode, blastapi, BlockReq, Thirdweb, nodies, Infura, ZAN (списки `~/research/arb/rpcs_arch.txt`, `rpcs_logs.txt` на Hetzner).
