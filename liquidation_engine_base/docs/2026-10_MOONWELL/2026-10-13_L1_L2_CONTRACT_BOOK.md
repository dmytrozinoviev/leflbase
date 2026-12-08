# MW-L: L1 (контракт) и L2 (книга и HF) — 13.10.2026

**Программа:** [MW0](2026-10-12_MW0_MOONWELL_PLAN.md) §5.0 (урезанный MW-L). **Статус:** L1 ✅ · L2 ✅ ·
на 13.10 код не был подключён к движку (это L3). **Сейчас (14.10):** контракт задеплоен без изменений —
`0xCA3709983d581ac5DA87770E2d1bc4A43385CC11`, книга работает в воркере, Moonwell LIVE — [L4 §4](2026-10-13_L4.md).

---

## 0. Коротко

- **L1 — `contracts/src/MoonwellLiquidatorV1.sol`:** флеш Morpho (0%) → `liquidateBorrow` → `redeem` → (mWETH: сырой ETH →
  `WETH.deposit`) → своп кодом v5 → возврат флеша → прибыль владельцу. Платного пути нет (решение 13.10).
  Fork-тесты на реальных событиях против победителя (M3): **9 / 9**, наш seize = seize победителя до 1e-6 во всех четырёх ликвидациях (OCR2-обёртка, проценты, залог mWETH, WETH/WETH).
- **L2 — `analysis/moonwell_hf.py` + `services/moonwell_book.py`:** модель — целочисленная копия Comptroller; **сверка
  с цепью: 1 585 / 1 585 позиций совпали до единицы** (не «по знаку»), реплей E2 показывает переход по процентам ровно
  там, где его взял победитель. Полный проход книги — **36 eth_call за 6.7 с** (4.4 подвызова на адрес вместо 23 в R4).
- **Что это даёт L3:** контракт сам приводит размер к допустимому и молча (событием) выходит, если стрелять рано или
  нечего, — значит, L3 может стрелять «к границе N\*» без точной модели размера; книга и модель дают кандидатов и
  момент перехода (цена OCR2-обёртки или проценты) без RPC в горячем пути.

---

## 1. L1 — контракт `MoonwellLiquidatorV1`

### 1.1 Поток

```
liquidate(mLoan, mColl, borrower, repayAmount, minProfit, deadline, legs)      — только операторы
  deadline прошёл → Skipped(EXPIRED)
  _size: seizeGuardianPaused → Skipped(PAUSED)
         accrueInterest(mLoan), accrueInterest(mColl)                          ← см. 1.2
         getAccountLiquidity: ошибка → Skipped(COMPTROLLER); shortfall 0 → Skipped(HEALTHY)
         repay = min(repayAmount|∞, closeFactor × borrowBalanceStored)          → 0: Skipped(NO_DEBT)
         seize > баланс mColl заёмщика → repay ← repay·bal/(seize+1)           → 0: Skipped(NO_COLLATERAL)
         изымаемое underlying > кэш mColl → repay ← repay·cash/(redeem+1)      → 0/нет кэша: Skipped(NO_CASH)
  MORPHO.flashLoan(loan, repay) → onMorphoFlashLoan:
         liquidateBorrow → код ≠ 0 → revert LiquidateFailed(code)              (Compound v2 не ревертит сам, R7)
         redeem(все полученные mColl) → код ≠ 0 → revert RedeemFailed(code)
         coll == WETH: обернуть сырой ETH (MWethDelegate → WethUnwrapper)
         ноги свопа (v5 дословно: пулы UniV3/SlipStream/PancakeV3 + белый список агрегаторов)
         баланс < до + флеш + minProfit → revert ProfitTooLow
  прибыль (loan) и остаток залога → owner; emit MoonwellLiquidated(repaid, seizedTokens, redeemed, profit)
```

### 1.2 Решения

| решение | почему |
|---|---|
| предпроверка **сама зовёт `accrueInterest`** обоих рынков | `liquidateBorrowInternal` начисляет долг и залог, затем Comptroller смотрит ликвидность по stored-балансам. После нашего начисления `getAccountLiquidity` даёт **ровно** вердикт протокола, в том числе для класса «перешёл по процентам» (E2: на N−1 по stored +$0.0012, с начислением пары — shortfall). Второе начисление внутри `liquidateBorrow` бесплатно (тот же ts) |
| размер приводится **на цепи** (close factor → залог → кэш) | долг растёт каждую секунду, конкуренты откусывают частями, кэш mUSDC неделями был 0 (R1). Без урезки — `TOO_MUCH_REPAY` (код), `LIQUIDATE_SEIZE_TOO_MUCH` (ревёрт глубоко внутри) или `TOKEN_INSUFFICIENT_CASH`. `repayAmount = 0` → максимум по close factor |
| `checkLiquidatable(...)` не view | для `eth_call` из гейта L3: те же причина и размер, что у выстрела |
| копия кода свопа v5, а не общий базовый контракт | v5 в бою (`0xABCDC1df…`), его байткод и тесты не трогаем (MW0 §3) |
| своп только UniV3-совместимые + агрегатор | R6: всё, кроме cbXRP/rETH крупнее ~$10k, проходит < 0.1% потерь |
| `receive()` + обёртка после `redeem` | mWETH = `MWethDelegate`: `doTransferOut` → `WethUnwrapper.send` → сырой ETH (R7) |

### 1.3 Fork-тесты (`contracts/foundry/MoonwellLiquidatorV1.fork.t.sol`)

Форк — **по tx победителя** (`createSelectFork(url, txHash)`: tx блока до него проигрываются): «N−1 + warp до ts(N)»
годится только для OCR2-обёрток и процентов. На Dual-обёртках (WETH, cbBTC с 28.08, cbXRP) цену применяет разлок Atlas
**внутри** блока N раньше победителя: в первом прогоне E3 так получил `HEALTHY` (ликвидность +$180).

| тест | событие | что проверено | итог |
|---|---|---|---|
| E1 early | $4 488, долг cbBTC / залог USDC, блок 50 256 392, победитель `0x8acf7afc` idx 252 — форк N−1 без сдвига | выстрел на блок раньше (обёртка ещё отдаёт старый раунд) | `Skipped(HEALTHY)`, без флеша ✅ |
| E1 размер победителя | тот же, форк по tx победителя | погашение 0.87892701 cbBTC | seize = победитель; изъято 73 169.25 USDC → своп SS3 → **прибыль 0.05284854 cbBTC ≈ $4.15k** ✅ |
| E1 максимум | `repayAmount` = ∞ | урезка до close factor | погашение **1.10079089 cbBTC** (победитель взял 80% допустимого) → прибыль 0.06336805 cbBTC ≈ $4.98k ✅ |
| E2 проценты | $1 315, тот же заёмщик, блок 51 018 339, `0xf00003bf` idx 75 | класс «цена не менялась» | seize = победитель; прибыль 0.01659941 cbBTC ✅ |
| E3 mWETH | долг USDC / залог WETH, блок 52 000 969, `0x41ecc061` idx 246 | redeem → сырой ETH → `WETH.deposit` → своп Uni 0.05% | seize = победитель; 0.0511 WETH → прибыль 8.64 USDC; ETH/WETH на контракте 0 ✅ |
| E4 один актив | WETH/WETH, блок 52 031 556, `0xfa35cf1a` | без ног свопа | seize = победитель; прибыль 0.0000609 WETH ✅ |
| S1 нет кэша | `0x2d7a6b61` (долг AERO, залог USDC, HF 0.84), блок R4 52 523 399, кэш mUSDC 0 | — | `Skipped(NO_CASH)` до флеша ✅ |
| G охрана | — | дедлайн → `Skipped(EXPIRED)`; не оператор → `NotOperator`; чужой колбэк → `BadCallback`; `minProfit` 1 cbBTC → `ProfitTooLow` | ✅ |

Первый прогон «N−1 + warp» дал 7/9: E3 — `HEALTHY` (Dual: разлок в блоке N, см. выше), E4 — `ProfitTooLow` (позиция на
N−1 отличалась от той, что видел победитель). Оба ушли после перехода на форк по tx; контракт не менялся.

Запуск: `cd contracts && FORK_URL=$RPC_INFURA forge test --isolate --mc MoonwellLiquidatorV1ForkTest -vv` (архив Infura;
форк по tx проигрывает до 250 tx блока — ≈ 25 мин на весь набор; при 429 Infura — один тест на `mainnet.base.org` с
`--fork-url https://mainnet.base.org --fork-retries 10 --fork-retry-backoff 2000 --compute-units-per-second 300`).

---

## 2. L2 — книга и модель HF

### 2.1 Модель (`analysis/moonwell_hf.py`)

Целочисленная копия `getHypotheticalAccountLiquidityInternal` (усечения `Exp` по шагам), `accrueInterest`,
`exchangeRateStoredInternal`, `liquidateCalculateSeizeTokens`. Проценты вперёд — только для рынков, переданных в
`accrue=` (для выстрела — двух рынков пары), до `ts=`; цена — применённая (`getUnderlyingPrice`) или подменённая
`prices=` (ожидающая цена OCR2-обёртки — её даст L3). `liquidation_quote` повторяет `_size` контракта (close factor →
залог → кэш) — L3 по нему решает «стоит ли» до `eth_call`.

Пересчёт долга вперёд идёт от `borrowBalanceStored` (principal/interestIndex Compound наружу не отдаёт): ошибка ≤ 1 ед. на
шаг — на решение не влияет.

### 2.2 Книга (`services/moonwell_book.py`)

| часть | что |
|---|---|
| рынки | `getAllMarkets` → статика (underlying, символ, знаки, доля протокола, фид оракула `getFeed(symbol)`) + состояние на блоке (цена, CF, er, borrowIndex, accrual ts, ставка, borrows/reserves/RF, cash, supply); глобально closeFactor 0.5, LI 1.1, `seizeGuardianPaused` |
| посев | книга R4: живые (долг ≥ $10, залог > $1) — 1 586 в книгу; плохой долг и пыль — 22 670 в «мёртвые» (не обновляются) |
| refresh | Multicall3 в две фазы: `getAssetsIn` → `getAccountSnapshot` только по своим рынкам; сбой пачки — исключение (три исхода RPC: «нет ответа» ≠ «нет позиции») |
| события | `log_filter()` для подписки (21 mToken + Comptroller; Mint/Redeem/Borrow/RepayBorrow/LiquidateBorrow/Transfer/MarketEntered/MarketExited) → `apply_log` кладёт адрес в `dirty`; Borrow незнакомца добавляет его в книгу; мёртвых будят Mint/Borrow/Transfer/MarketEntered |
| уровни | hot (HF < 1.05) / warm (< 1.25) / cold — для каденции обновления |
| RPC | `call(to, data, block)` извне: L3 привяжет протокольный пул le-base; `rpc_caller` — для приёмки и стендов |

### 2.3 Приёмка (M2) — ✅ `runs/mw_l2_accept_20261013_0719.txt` (Hetzner, бесплатные узлы, блок 52 543 305)

| | |
|---|---|
| рынков | 21; closeFactor 0.5, LI 1.1, seize не на паузе |
| посев | живых 1 586, мёртвых 22 670 |
| refresh всей книги | 6.7 с, **36 eth_call**, 6 992 подвызова (4.41 на адрес; R4 — 23) |
| **сверка с `getAccountLiquidity`** | **1 585 / 1 585 совпали до единицы**, расхождений 0, ошибок 0 |
| shortfall > 0 сейчас | 4 адреса, $127.9k (те же, что в R4: ждут кэша USDC/cbETH) |
| уровни | hot 93 ($692k), warm 275, cold 1 217 |
| CPU модели | 0.005 мс на адрес |
| **E2 (проценты, 51 018 339)** | на N−1: модель = цепь = ликвидность +1.22e15 (+$0.0012); проекция процентов mcbBTC+mUSDC до ts(N) → **shortfall $0.093** — переход виден только с начислением пары ✅ |

Цена горячего пути для L3: hot 93 адреса ≈ 2–3 eth_call на проход → каждый блок ≈ 1–1.5 eth_call/с; рынки — 1 eth_call
(≈ 230 подвызовов) на тик.

Офлайн-тесты: `tests/test_mw_l2_book_2026_10_13.py` — 11 (формулы, ожидающая цена, проценты пары, урезка размера как в
контракте, события, двухфазный refresh на подставном Multicall3).

---

## 3. Что дальше (L3, ≈ 16–19.10, после суточного разбора R3b)

1. Флаги `MOONWELL_ENABLED` (off/live), `MOONWELL_CONTRACT_ADDRESS`; при off — ни тредов, ни RPC (M1).
2. Книга на протокольный пул + подписка `log_filter()` по WS; refresh грязных в том же тике, hot — каждый блок.
3. Раунды OCR2-обёрток из потока флешблоков → ожидающая цена → `liquidity(prices=…)` → N\* → выстрел в цикле `svr_shot`.
4. Реактивный путь: `liquidity(accrue=пара, ts=ts(N+1))` → shortfall → выстрел.
5. Гейт: `checkLiquidatable` через `eth_call` на `latest`, мин. прибыль, ставка от премии (R3), попадание в fb1 (R3b).
