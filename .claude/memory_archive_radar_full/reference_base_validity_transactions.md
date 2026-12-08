---
name: reference-base-validity-transactions
description: "Base validity tx (Cobalt; ✅ 16.11 страж внутри блока бесплатен 2/2, пул ожидающих вытесняет tip ≤0.4 gwei, mainnet с ~11.10.2026): base_sendRawTransactionValidity — tx ждёт в пуле секвенсера, пока не выполнятся условия на storage/balance/nonce/block_number; ✅ проба VT 05.11 после Denim: 23/23 в ТОМ ЖЕ блоке за триггером (tip выше → idx+1 всегда); 🔴 22.11 проба удержания: исполняется ≈5–10% при любых чаевых, «ok» ≠ удержание"
metadata:
  node_type: memory
  type: reference
  originSessionId: 815addf2-4839-4913-bc52-eebf678fd842
  modified: 2026-11-05T18:53:06.511Z
---

Найдено 05.11.2026 (после Denim), в репо Radar до этого не упоминалось.

- RPC `base_sendRawTransactionValidity(rawTx, {validity:[{type,params}]})`; эндпоинт `https://mainnet-sequencer.base.org` (mainnet.base.org — недокументированно).
- Предикаты: `storage` (address, slot, op, value, mask), `balance`, `nonce`, `block_number` (верхняя граница обязательна; 🔴 **на mainnet окно 15 с**, не 60 — ошибка «maximum validity window of 15 seconds»), `flashblock_index` (после Denim отклоняется). Операции < <= = != > >=, до 64 шт., все через AND.
- Проверка — по состоянию прямо перед исполнением tx; по стороннему справочнику basehub, более ранняя tx в том же блоке может сделать её допустимой. Место не резервируется, порядок — обычный по комиссии. Невключённая tx бесплатна, включённая платит газ даже при ревёрте.
- Источники: docs.base.org/specifications/build-transaction/validity-transactions, basehub.org/api-reference/validity-transactions, base.org/blog/cobalt (30.09.2026).

**Для нас:** условие пересчитывается внутри блока (проба ниже), поэтому предикат на слот оракула (transmit Moonwell/Chainlink) или `block_number` ≥ блок разлока Dual (время блока после Denim детерминировано: ровно 200 мс) даёт тот же блок, а не N+2. Это противоречит выводу [[project-base-own-node-n-plus-1]] о том, что «рычаг — только tip». Решение о своём узле (06.11) — пересмотреть. Связано: [[project-base-denim-2026-11-05]].

**✅ Проба VT 05.11 19:05 UTC (mainnet, после Denim; `scripts/vt_probe.py`, `~/probes/vt_20261105_1902/`):** B отправлена через
`base_sendRawTransactionValidity` на mainnet-sequencer за 1 с до триггера A (наш WETH.deposit). Итог — **23 из 23 в том же блоке за A**:
storage, tip B > A → idx A+1 8/8; storage, tip B < A → тот же блок, idx +2…+19 (8/8; между eligible порядок по tip);
nonce → A+1 7/7. Контроль (условие истинно сразу): легла 7/7, блок через ≈330 мс после отправки. B раньше A — 0. Газ ≈0.00009 ETH.
Кошельки пробы A `0xE4b380cA`, B `0x733366D2` (ключи `~/probes/c3/keys.json`), пополнены 0.0005 с KEY_1 (stop→tx→start, nonce 244).
Не проверено: что tx, которая так и не стала допустимой, ничего не стоит (ни одна не истекла); поведение за metacall Atlas
(изменение состояния внутри чужой tx) — тот же механизм, но нужен боевой случай; конкуренция за idx+1 решается tip.

**🔴 LIVE в le-base 05.11:** VT6 19:20 (`1f00ccd8`, `V6_VT_ENABLED=1`) — пачка V6 с условием разлока Atlas (Dual слот 0xd бит 80 ≥ R) за metacall; VT2 19:30 (`e2e9be9d`, `VT2_ENABLED=1`, полоса KEY_2 `0x3F41272b` вне пула) — путь 2, условие на answer(R+1) слота keccak(R+1,12) OCR2. Приёмка по событию: `[V6] vt result landed` + `place verdict=after_meta`; `[VT2] landed`. Дальше: Moonwell (те же фиды/слоты), хвост пути 1 и N* без разлока (условие block ≥ N*). Модуль `services/validity_tx.py`.

**🔴 Факты живых тестов 05.11 (кошелёк пробы B):** окно 15 с; замена тем же nonce — только с tip выше (ниже → underpriced): это ЗАМЕНА, не «ИЛИ» — одна условная tx на nonce/полосу; после истечения та же tx с тем же tip принимается снова (продление). Из этого: VT6 продлевает каждые ~13 с и за 10 блоков до N* без разлока меняет условие на block ≥ N* (путь 1 без разлока); VT2 (KEY_2) — один слот на полосу, выбирает лучшее из Morpho V6 и Moonwell liquidatePaid (VTM 19:47, `2eeaa5a2`). Больше параллельных целей = больше выделенных полос.

**Сверка со спецификацией docs.base.org (06.11):** маска = `(storage & mask) cmp value` — наш код верен; условие проверяется перед каждой tx, допустимой может стать в том же флешблоке; замена тем же nonce — с ценой выше (и maxFee тоже); в доках окно «60 с», живой mainnet — 15 с (верим замеру); порядок между допустимыми и резерв места НЕ гарантированы; коды ошибок «not yet stable» → решения о nonce только по счётчику цепи; nonce-предикат при несовпадении tx не истекает.

**Ревью 06.11, `608792f2` (LIVE 06.11 00:49 вместе с `db1ccc2d`, `ef3a9c95`):** порог VT6 = max(latest, R) (отставший узел давал условие, истинное сразу); nonce по цепи (`validity_tx.settle`); продление до истечения с бампом (`VT_RENEW_*`); maxFee = base×4+tip; `V6_VT_EXTRA_LANES` (пусто — владелец выбирает ключи/пополнение); VT2 читает раунд с цепи + хук Moonwell `on_round_agg`; прогрев пути 2 до HF 1.03. На 06.11 ни одной боевой посадки: nonce KEY_2 = 139 как при выкладке.

**✅ Проба VTG-P 16.11 (локально, `liquidation_engine_base/scripts/vt_guard_probe.py --mode xfer`, кошельки A/B пробы + новый C `0x6B2c10BE`, ключи `~/probes_local/vtg/keys.json` на Mac):** страж работает ВНУТРИ блока — B (условие «триггер И balance(C) не изменился», tip 0.7) обошла C (tip 1.2) в том же блоке → B не включена, nonce/баланс B без изменений 2/2; контроль без стража — B легла за C 2/2. Невключённая условная tx = $0 (подтверждено). 🔴 Пул ожидающих условных tx секвенсера 16.11 переполнен: `txpool is full`, ожидающие с tip ≤ ~0.4 gwei вытесняются (0.04–0.08 не легли ни разу, 0.4 — 1 из 2 выпал); условие, истинное сразу, проходит и при 0.08. Стоимость пробы ≈ 0.00023 ETH ($0.41).

**🔴 22.11 19:00 UTC проба удержания (arb_engine_base S7, `research/s7/retention_probe.py`, кошельки A/B пробы 16.11):** 50 пар —
validity-tx исполняется лишь ≈ 5–10% при ЛЮБЫХ чаевых 0.001–0.4, при maxFee 0.75, со своим потоком ордеров и без него, даже
когда условие истинно уже при отправке (0.012 → 0/4; 0.4 → 2/2, но через 10–44 блока). Ответ «ok» ≠ удержание. Один пул
(дубль → already known). 05.11 было 23/23. Соперники слоя А при этом ложатся за триггером с 0.001 → у них другой путь.
**Любая модель на validity-tx — сначала проба исполнения, не приёма.** Отчёт: arb_engine_base/docs/sessions/S7_2026-11-22.md §8.
**🔴 22.11 19:15 (S7 §9):** 1:1 проба 05.11 (storage, maxFee 3·base+tip, tip 0.10) с Mac и US-East, входы mainnet-sequencer / mainnet.base.org / publicnode / Ankr (оба пересылают метод), maxFee 0.75 — **0/11**. Секвенсер публично: только base_sendRawTransactionValidity (bundles/conditional/private — not allowed); mainnet.flashblocks.base.org не резолвится. Соперники слоя А ложатся за триггером с 0.001 → непубличный вход. Пробы P1 21–22.11 мерили ТОЛЬКО приём.
