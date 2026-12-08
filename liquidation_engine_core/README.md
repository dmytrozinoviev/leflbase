# liquidation_engine_core (lec) — малое ядро ликвидаций

Одно ядро на мелкие сети: процесс на сеть из `networks/<net>/network.toml`, адаптеры семейств (Aave V3, позже
Morpho), триггер — transmit Chainlink в блоке `pending`. Первый рынок — **Gnosis Aave V3** (бэкран transmit в том же
блоке, δ = 0). Хост — Hetzner `pylnist`.

- **План и сессии:** [`docs/PLAN_2026-10-15.md`](docs/PLAN_2026-10-15.md) — статус каждой сессии ведётся там.
- **Почему так:** ИТОГ §4.3 ([`../liquidator_market_analysis/market_scan_2026-10/ИТОГ_2026-10-11.md`](../liquidator_market_analysis/market_scan_2026-10/ИТОГ_2026-10-11.md)),
  пробы Gnosis G0–G11 ([`…/networks/gnosis/README.md`](../liquidator_market_analysis/market_scan_2026-10/networks/gnosis/README.md) §8).
- 🔬 **Arbitrum — лёгкий движок по денежным путям (16.11, исследование):** [`docs/ARBITRUM_LIGHT_2026-11-16.md`](docs/ARBITRUM_LIGHT_2026-11-16.md) — хвост за Atlas (Aave) + бэкран transmit (Morpho), что брать из lec / v3 / le-base, пробы ARB90 и FEED72 на Hetzner.
- **Robinhood Chain (Morpho, ⏸ отложено 29.10):** [`docs/ROBINHOOD_2026-10-29.md`](docs/ROBINHOOD_2026-10-29.md) — что выяснено, что нужно (адаптер Morpho + триггер по фиду), открытые вопросы (задержка Hetzner).
- **Контракт:** `contracts/src/AaveLiquidatorV5.sol` — с 15.10 источник правды здесь (копия le-base a1e6d052).

**Статус 16.10:** S0 — структура и копии; **S1 ✅ — `core/` рабочий** (config, rpc, sender, wallet, tg, journal,
smoke; pytest 29/29, смоук на Hetzner 22/22); **S2 ✅ — книга Aave V3** (`adapters/aave_v3/book.py`, `hf.py`,
`core/multicall.py`): 286 позиций = G8, HF = пул до wei; pytest 43/43; слежение 1 ч на Hetzner 712/712 блоков, пропусков 0. S0b ✅ (финал G4: δ = 0 → 90% в блоке transmit, 0% до).
**S3 ✅ (16.10) — триггер** `triggers/chainlink_ocr/`: `pending.py` (опрос pending, группы transmit по блоку), `decode.py`,
`override.py`, `detect.py` (один eth_call по кандидатам книги под подменой агрегатора), `feeds.py` (набор фидов с цепи),
`replay.py` (приёмка: реплей G11 через код ядра — 191 / 191), `live.py` (приёмка: живой прогон 2 ч — наши 5/5, все OCR 32/35, увидели → список p50 154 мс).
**S4 ✅ (16.10) — выстрел** `adapters/aave_v3/shot.py` (план пары / размера по правилам пула, маршруты по графу `[pools]`,
симуляция одним eth_call с точным профитом, подпись с ценой transmit, fan-out), `liquidator.py` (кодек контракта,
виртуальный контракт через state override — симуляция до деплоя), `shot_replay.py` (приёмка: реплей года — 154 события
с профитом = 94% премии, `docs/s4_replay_1016.txt`), `shot_fork.py` (стенд anvil: деплой + настоящая tx оператора —
6 / 6 исполнены, профит = симуляции до wei, `docs/s4_fork_1016.json`); pytest 62/62 (Mac и Hetzner).
**S5a ✅ (16.10) — подготовка деплоя** `contracts/scripts/deploy_gnosis.sh` (сухой по умолчанию, деплой из артефакта
ядра, явные nonce, идемпотентный `--configure`, Blockscout), `adapters/aave_v3/preflight.py` (G0: OEV/SVR, ревизия, фиды,
пулы; `setup` — чего не хватает контракту; `code` — код в сети = артефакт), `canary.py` (`liquidate` по здоровой позиции
→ `AaveSkipped(healthy)`), `deploy_rehearsal.py` (шок фида на форке головы → ядро стреляет через развёрнутый контракт:
3 / 3 tx, `docs/s5a_*`); pytest 68/68 (Mac и Hetzner).
**S5b ✅ + S6 ✅ LIVE + S7 ✅ (16.10)** — контракт `0x3175E4B2340E4b19dF0e28a810cB08D8c13c3D7A` в Gnosis (код = артефакт, боевая канарейка PASS); `main.py` сервисом `lec-gnosis` на Hetzner в `MODE=live` (канарейка в бою, трекер квитанций, сверка с рынком «почему не мы», heartbeat, сторож); TG-бот ядра: `/status /book /shots /missed /canary /latency /feeds /rpc /errors /pause /resume /mode /mode_sim /mode_live /restart`. Деплой — только `bash deploy/deploy.sh` (сухой; `--go`), проверка — `bash deploy/healthcheck.sh`; kill — `/pause` или `data/STOP` на сервере; pytest 79/79. **Приёмка S6 ✅ 17.10** (22.5 ч LIVE: 0 сбоев, канарейка 30/30, b0 за transmit 80%, газ ≈ 0.008 xDAI/сут); выстрел и сверка в бою — по первому событию рынка. **S8a ✅ 17.10** — HF под ценой transmit локально (1 мс вместо eth_call 150 мс; `eth_call` — сверка после решения; приёмка `python -m triggers.chainlink_ocr.local_check`), поздний transmit (≥ 4.3 с в слоте) — выстрел без симуляции; pytest 84/84. **S7 приёмка ✅ 17.10** — реплей сверки на 204 событиях R1y (`python -m triggers.chainlink_ocr.recon_replay`): победители 204/204; найдено и исправлено 3 дефекта сверки (окно «почему не мы», ставка = чаевые факта, сбой чтения tx); pytest 85/85. **S8b ✅ 17.10** — отказ цены одного резерва (как GNO 29–30.09) не валит книгу и обнаружение (прошлая цена / позиции без пересчёта, тревога в TG); команда `/stress` — заряд книги по запросу; pytest 91/91.
Итоги — в плане §3 S3 / S4 / S5 / S6. Оставшиеся копии (`adapters/aave_v3/v3_pool_state.py`, `triggers/chainlink_ocr/oracle_px.py`)
ещё импортируют модули своих движков и не запускаются до своей сессии (таблица в плане §2).

Локально: `python3.11 -m venv venv && venv/bin/pip install -r requirements.txt`; `venv/bin/python -m pytest -q tests`;
`venv/bin/python -m core.smoke --network gnosis [--no-tg] [--keyfile F --key-var V]`;
`venv/bin/python -m triggers.chainlink_ocr.replay run` (архивный узел, ≈ 2 мин); `… .live --minutes 120`; `venv/bin/python -m adapters.aave_v3.shot_replay` (S4, архив, ≈ 9 мин); `… shot_fork --b0 47211474` (стенд, нужен anvil, ≈ 2–3 мин на событие). S5: `… preflight g0`; `bash contracts/scripts/deploy_gnosis.sh --operator 0x… --ledger` (сухо; `--go`); `… canary` (сухо; `--go`). На Hetzner — `/opt/lec` (venv uv 3.11).
