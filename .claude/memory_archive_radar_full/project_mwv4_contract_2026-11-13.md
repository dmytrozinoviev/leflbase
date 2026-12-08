---
name: project-mwv4-contract-2026-11-13
description: С 13.11 20:24 боевой Moonwell — MoonwellLiquidatorV4 0xf7fDF5a7…27E4; граница redeem в старших битах deadline → дешёвый Skipped(5/9); MOONWELL_CONTRACT_V4=1 только вместе с адресом
metadata:
  node_type: memory
  type: project
  originSessionId: 71e419ab-8f19-43bd-af7b-d5b46b1a03a2
  modified: 2026-11-13T20:28:23.103Z
---

Боевой контракт Moonwell с 13.11.2026 20:24:50 UTC — **MoonwellLiquidatorV4 `0xf7fDF5a72b3888eeD5Df1ffc8EEeA164c88E27E4`** (`821abb83`; owner 0x567E nonce 244, операторы KEY_1..4). Прежний V3 `0x2Dc6…4C43` остался с операторами — откат: адрес V3 в `.env` + убрать `MOONWELL_CONTRACT_V4` + restart.

V4 = V3 + граница нашего redeem (залог underlying) в старших 128 битах `deadline` (младшие 64 — ts), ABI/селекторы V3. Кэш залога < границы → `Skipped(5)` до accrue/getAccountLiquidity (≈56k газа на tx против 1.87M реверта 13:32); размер после клампов < границы → `Skipped(9)` (≈0.76M). Движок пакует границу `MOONWELL_MIN_REDEEM_FRAC` 0.5 × redeem плана (`moonwell_shot.pack_deadline/floor_redeem`; выстрелы, MVT, VT2).

**Why:** реверт `ProfitTooLow` по выбранному кэшу стоил полные чаевые за миллионы газа — см. [[project-mw-cash-push-minus-2026-11-13]].
**How to apply:** `MOONWELL_CONTRACT_V4=1` ставить ТОЛЬКО вместе с адресом V4 (на V3 упакованный deadline = «без срока»); новые контракты Moonwell — форк-тесты V3 (`foundry/MoonwellLiquidatorV3.fork.t.sol`) прогонять и на них; форк — Tenderly по одному тесту (drpc режет 429). Приёмка — по событию: `MoonwellSkipped(5|9)` с малым газом вместо ProfitTooLow.
