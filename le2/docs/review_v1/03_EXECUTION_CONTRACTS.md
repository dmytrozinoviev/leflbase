# Ревью v1 · 03 · Исполнение и контракты

Срез ревью 08.12.2026: `workers/`, `core/adapters/`, `contracts/` le-base. Все пути ниже — относительно
`archive/liquidation_engine_base/`. Боевые адреса — из `.claude`-сводок (`.env` не читался).

## 1. Пути исполнения

Общий триггер: WS `logs`/`newHeads` (Denim, `services/denim_feed.py`; до 05.11 — флешблоки) ловит transmit Chainlink →
`services/flashblocks_feed.py:640-720` (`_handle_oracle`) → `svr_shot.on_transmit` (:2107) и `on_round_async` (:486).
Второй источник — `svr_apply_scheduler.py:1101` (sealed-блок); вход на разлок Atlas — `on_unlock` (:648). После Denim
всё живое построено на **validity tx**.

| путь | статус 21.11 | файл / вход |
|---|---|---|
| **LEFT** (ранг > `V6_ATLAS_CAP`=30) | LIVE, KEY_3 | `workers/v6_batch.py:672-708`, `_vt_left_start` :2435, `_vt_start_on` :2755 |
| V6 / VTS2 / VTM2 / VTA / VTD / VTC | LIVE, KEY_4 (≈0 ETH) | `v6_batch._on_round` :579-818 |
| **VT2G** | ВЫКЛ 20.11 | `workers/vt2_transmit.py` (`place` :613, `tick` :937) |
| **MVT** | LIVE, KEY_2 | `workers/mw_vt.py` (`place_new` :550, `tick` :727) |
| MCV | ВЫКЛ | `workers/mw_cash_vt.py` |
| Moonwell 1–7 | ВЫКЛ | `moonwell_worker.py` + `moonwell_shot.py` |
| Gov (8) | ВЫКЛ | `moonwell_gov.py`, `moonwell_gov_fire.py` |
| SVR_SHOT B4b / BR20a/b | наследие | `svr_shot.py` (`arm_live` :1250, `fire_at` :1809) |
| реактивный Morpho | наследие | `morpho_gate.py`, `morpho_armed.py`, `morpho_rbf.py` |
| Sniper (Aave v3, 16 гейтов) | наследие | `sniper_loop/gates/oracle/broadcast.py` (~7.3k) |
| MSV | тень | `msv.py` |
| Atlas solver | ВЫКЛ 20.11 | `scripts/atlas_solver_bot/` + `AtlasSolverV1–V3.sol` |

**LEFT/V6 пошагово:**
1. transmit Dual → `svr_shot._round_scan` (:574) пересчитывает HF позиций фида по цене раунда (`scan_candidates` :350,
   без RPC) → `v6_batch.on_round` (`svr_shot.py:637`).
2. Отбор: VTS2 `vts2_pick` :945; средние `vt_mid_pick` :1505; LEFT `left_pick` :1008; хвост/пыль `vt_split_dust` :914.
3. План: `_build_plans` :820 → `morpho_v5_router.plan_split` (тиковая модель UniV3, налив по ногам, общая ёмкость
   `cap_used`); ALB `left_book_atlas` :1052 бронирует ёмкость под продажу Atlas.
4. Calldata: `encode_lite` :200 → `MorphoLiteLiquidator.liquidate(mp, borrower, minProfit, route)`; иначе `encode_batch` :78 →
   `MorphoBatchLiquidatorV7.batch(mp, borrowers, minEach, minGross, minProfit, deadline, maxPrice, legs, maxSeized)`;
   `with_gas_floor` :259 поднимает minGross до стоимости газа.
5. Отправка: `_vt_sign_send` :2228 → `validity_tx.send` (`mainnet-sequencer.base.org` + хедж, `services/validity_tx.py:113`).
   Предикаты: `unlock_predicate(agg, thr)` (latestSecondaryRoundId ≥ R, бит 80 слота 0xD); `block ≤ ub`; страж слота
   `position[id][borrower]` (`vts2_predicate` :967, `guard_pred` :974); опционально `safe_pool_preds` :1258 (sqrtPrice пулов
   в коридоре); повторный заход в N\* — `pred_block(>=N*)` :3001.
6. Подтверждение — **по счётчику nonce на цепи** (`validity_tx.settle`/`chain_nonce`); замена ×`VT_REPLACE_BUMP`
   (`_resend` :3189); отмена пустыми tx (`_vt_cancel_send` :2551).

**VT2G:** предикат answer(R+1) — младшие 192 бита слота `keccak(R+1, 12)` агрегатора OCR2 пересёк порог (`predicates` :162);
страж shares ≥ / collateral ≤ (`guard_preds` :349); порог — замкнутая форма HF ∝ ratio^e; лимит газа через eth_call с
заглушкой оракула (`g_gas_limit` :437); секвенсер ставит tx сразу за transmit (23/23).

**MVT:** тот же предикат, слоты OCR2 0xB/12 или Dual 0xD/17 (`LAYOUTS`); страж `accountBorrows[borrower].principal`
(:188); цепочка до `MW_VT_MAX_TXS`, nonce по убыванию порога; `MoonwellLiquidatorV6.liquidatePaid` — платный разлок через
`ChainlinkOEVWrapper.updatePriceEarlyAndLiquidate` или обычная ликвидация.

**MCV:** кэш рынка залога (storage, маска 255 бит) ≥ redeem × mult, страж principal, `block ≤ ub`; переподпись ~15 с.

**Gov:** за PREP_SEC до ETA пачка `executeAndLiquidate(VAA, deadline, shots)` (:253), `moonwell_shot.fire_at` к
ts(N_eta)+offset, хвост nonce+1 (MGT).

**Обычные выстрелы:** `_fire_async_coro` (`sniper_broadcast.py`, гонка HTTP PRIMARY→FALLBACK) + `services/seq_sender.py`
(keep-alive HTTPS к секвенсеру, FIFO на полосу); чаевые `cache/gas_cache.get_fire_fee_params_wei(race=True)` (:306).

## 2. Контракты

Последние боевые: **MorphoLiteLiquidator** `0x855DBd30…` (`contracts/src/MorphoLiteLiquidator.sol`, 296 строк);
**MorphoBatchLiquidatorV7** `0xB94a2a58…` (512); **MoonwellLiquidatorV6** `0xFB5149a7…B815` (640); gov — MoonwellLiquidatorV2
`0x6e5d…f47a`; AtlasSolverV3 выключен.

**Флеш и своп:**
- Lite и V5 — без флеша: колбэк `Morpho.liquidate(..., data)` → `onMorphoLiquidate` (залог до, долг после колбэка),
  `MorphoLiteLiquidator.sol:158-211`; комиссии и накладных ≈0.
- V7, Moonwell V1–V6, AtlasSolver — `MORPHO.flashLoan` (0%), `V7.sol:268`, `onMorphoFlashLoan` :287. Balancer/Uniswap flash
  не используются; Aave `flashLoanSimple` — только в наследии `FlashLiquidator*.sol`.
- Своп напрямую `pool.swap` в UniV3-совместимые: Uniswap V3, Aerodrome SlipStream (обе фабрики), PancakeSwap V3.
  Пулы — `core/adapters/v5_pools.py` (генерируется). Ноги в bps, `bps=0` — остаток. В V7 опционально `HOP_AGGREGATOR`
  (белый список `swapTargets` :451-459); в AtlasSolverV3 — Kyber с фолбэком.

**Защита от проигрыша:**
- `operators[msg.sender]`.
- Дешёвые `BatchSkipped` (событие вместо реверта, ≈40–90k): deadline; `maxPrice` (раунд не применён); нет ликвидируемых
  (HF на цепи по правилам Morpho, `_size`/`_plan`); `minGross` < стоимости газа.
- `ProfitTooLow` (revert) в колбэке.
- Moonwell V4/V5: в старших битах `deadline` — пол кэша и долга → `Skipped(NO_CASH/SHRUNK/TAKEN)` за десятки тысяч газа.
- Колбэки: transient-флаг входа (`tstore T_IN_LIQ`), ожидаемый пул и потолок платежа (`_payPool` :266-273).
- Прибыль сразу owner'у (`0x567E`, EIP-7702).
- **Главная защита — предикат validity tx**: tx не попадает в блок, если цель взяли; пустая посадка стоит 0.

**Качество Solidity — хорошее:** 0.8.28, transient storage, кастомные ошибки, без OZ; математика — копия Morpho MathLib
(VIRTUAL_SHARES, LIF через LIQUIDATION_CURSOR, `_wTaylorCompounded`); форк-тесты `contracts/foundry/*.fork.t.sol`.
Минусы: версии через копипасту (V5→V6→V7, MW V1→V6 «byte for byte + дельта», 6 почти одинаковых по 440–640 строк);
параметры в битах `deadline` ради ABI; в Lite нет deadline/maxPrice (не нужно — страж в предикате).

**Брать в v2:** `MorphoLiteLiquidator.sol` как есть (образцовый); `MorphoBatchLiquidatorV7.sol` для пыли; один чистый
Moonwell (liquidate + liquidatePaid + полы кэша/долга явными аргументами, same-market из V6). `MorphoLiteLiquidatorV2`
(вложенные колбэки) — 698k против 658k у V7, выигрыша нет.

## 3. Газ, гонка, приоритет на Base

- Время блока детерминировано (`services/base_time`, 200 мс от якоря); N\* для Dual — первый блок с ts > ts(transmit) +
  cutoff (`svr_shot.apply_block` :97); разлок пишет `latestSecondaryRoundId`.
- N+2 → всё на стоящих validity tx: секвенсер ставит их в блок триггера сразу за ним (idx+1 при tip выше триггера).
- Ограничения VT (`validity_tx.py`): окно ≤15 с (`ub` обязателен, `vt_window` 65 блоков); проверка gas × maxFee **каждой**
  tx против баланса; maxFee = base × `VT_BASEFEE_MULT`(4) + tip (`max_fee_wei` :176); замена ×1.2 к tip и maxFee; судьба
  nonce — только по счётчику цепи (`chain_nonce` берёт максимум виденного); сбой RPC ≠ вердикт.
- Порядок в блоке — по priority fee → type-2, вся конкуренция через tip.
- Ставка: `value_tip_gwei` = pct × приз / лимит в [пол, потолок] (:2050) → обрезка под баланс (`vt_tip_wei` :2020) →
  `snap_tip_wei` :2033 → `spend_cap_wei` (газ ≤ `V6_VT_SPEND_PCT` приза); LEFT — лимит одиночки ≤450k.
- Эмпирика: tip ≈ баланс ÷ лимит; **газ контракта — главный рычаг** (инвентарные 126–218k против наших 500–800k;
  отсюда V7 → Lite: 241k у победителя против 446k–1M).

## 4. Дублирование и сложность

- ~40.5k строк workers+adapters; `config.py` 1133 параметра (V6_ 172, MOONWELL_ 151, MORPHO_ 150, SVR_ 75, VT2 33,
  MW_VT 26, MW_CV 27); в `v6_batch.py` 237 обращений `getattr(config…)`.
- **Пять реализаций «стоящая validity tx на полосе»**: v6_batch (главная + LEFT), vt2_transmit, mw_vt, mw_cash_vt, msv.
  Повторяются `_lane/_rpc/_base_wei/_eth_usd/tick/worker/stats/status_line` (3–6 файлов), `tx_slot/read_round/_bisect_ratio`
  (mw_vt и vt2_transmit) + своя подпись, settle, откат nonce, замена, TG.
- Три стека обычной отправки: sniper_broadcast, seq_sender, `fire_at` в moonwell_shot/svr_shot.
- Мёртвое для v2: sniper_* + decision/hf/position_breakdown/attack_window_refresh/price_worker (~12k, Aave-эпоха);
  compound_*, aave_*, gmx_oracle_signal, fragility/pressure/radar/near_cascade/crash_promotion; morpho_gate/armed/rbf;
  svr_shot B4b (оставить модель раунда); MCV, gov-fire, MW 1, 3–7, MSV; контракты `FlashLiquidator.sol` (1332),
  `FlashLiquidatorProtocol.sol`, `AaveLiquidatorV5`, MW V1–V5, AtlasSolver V1–V3, LiteV2.
- `v6_batch.py` (4254): цепочка VTS2 → средние → одиночки → хвост → пыль на одной полосе + вытеснение, отмена, N\*-добор,
  P4-страж, ALB, суточные бюджеты, ~20 патчей (VTE/VTF2/VSL2/LPR/LS450…). В бою 21.11 работала одна ветка — LEFT одной
  одиночкой (`V6_VT_LEFT_MAX_TXS=1`, `V6_VT_LEFT_CHUNK=1`).

## 5. Минимальный набор исполнения для v2

1. **Один модуль `vt_lane`**: подпись coincurve, type-2, maxFee = base×k + tip; отправка в секвенсер с хеджем
   (`services/validity_tx.py` почти целиком: предикаты, `send`, `classify`, `chain_nonce`, `settle`); замена ×1.2, отмена,
   откат nonce только по цепи; TG-итог по квитанции. Стратегии — поставщики плана (цель, calldata, предикаты, приз, газ).
2. **Стратегия A — Morpho за разлоком** (LEFT/VTS2 в одном виде): модель раунда без RPC (`scan_candidates` + `round_state`),
   цели вне Atlas — по одной на tx через Lite; предикаты: разлок R + `ub` + `position` (shares ≥, collateral ≤); V7 для пыли.
3. **Стратегия B — transmit OCR2 на R+1** (VT2G для Morpho, MVT для Moonwell), общий код слотов агрегатора (hotVars,
   `keccak(R, p)`, проверка раскладки на старте); порог — замкнутая форма или бисекция HF.
4. **Ставка — одна функция**: pct × приз / газ → баланс → snap → потолок трат; лимит газа минимальный (Lite, ≤2 хопа).
5. **Роутер**: `morpho_v5_router` + `v5_pool_state`, общая ёмкость на раунд, бронь под продажу Atlas.
6. **Контракты**: MorphoLite как есть; V7 опционально; один чистый Moonwell.

Оценка: ядро исполнения v2 ≈2–3k строк Python и ~60 параметров вместо 40k и 1133.
