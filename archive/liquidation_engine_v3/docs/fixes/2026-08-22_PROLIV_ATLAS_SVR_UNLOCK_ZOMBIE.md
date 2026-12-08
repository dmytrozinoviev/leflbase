# Пролив 22.08.2026 — все ликвидации забрал Atlas, наши два выстрела были зомби

**Окно:** 2026-08-22 05:09–05:12 UTC (WETH −4.0% $2504→$2403, LINK −10% $12.30→$11.05).
**Итог:** 0 взятых позиций, 2 реверта `not_liquidatable` (~$0.57 газа), kill switch чист.

---

## 1. Что было на чейне

Скан Aave v3 Pool / Morpho Blue / 4 Comet'ов Compound за 00:00–06:40 UTC
(блоки 497025600–497120563) — **3 ликвидации Aave, все три Atlas**
(`to` = EntryPoint `0x8ad1ae9d…`, селектор `0x4317ca01` `metacall`);
Compound 0 absorb, Morpho 0.

| Время UTC | Блок | Заёмщик | Пара | tx |
|---|---|---|---|---|
| 03:20:35 | 497072981 | `0xfc7fafdb` | — | `0x706d203e…` |
| 05:11:24 | 497099547 | `0x07c4e9Ff` | WETH/USDC $10 136 | `0xb377131d…` |
| 05:11:39 | 497099605 | `0x548998f3` | LINK/USDC $1 557 | `0x7564e99a…` |

## 2. Почему их нельзя было опередить

`SecondaryRoundIdUpdated` (топик `0x8d530b9d…`, досрочный SVR-unlock) эмитится
**внутри самих ликвидационных tx Atlas** — проверено логами агрегаторов
`0xa5e1a369…` (WETH) и `0x4c76F02E…` (LINK):

```
WETH  AnswerUpdated 2406.66  блок 497099538  05:11:22   ← цена появилась в агрегаторе
WETH  SecondaryRoundIdUpdated блок 497099547 05:11:24   ← в tx 0xb377131d = ликвидация Atlas
LINK  AnswerUpdated 11.047   блок 497099596  05:11:36
LINK  SecondaryRoundIdUpdated блок 497099605 05:11:39   ← в tx 0x7564e99a = ликвидация Atlas
```

До их tx applied-цена `AaveOracle.getAssetPrice` была ВЫШЕ liq_price
(`0x07c4e9Ff`: applied **2426.22** против liq **2410.47**), т.е. позиция была
нелликвидируема ни для кого, кроме держателя unlock'а. Наши гейты держали верно:

```
05:10:59  GATE12_oracle  oracle_above_liq_confirmed  applied=2426.22 > liq=2410.47
05:11:22  GATE12s_svr    svr_applied_unknown         ws_lead=939ms, окно apply
05:11:24                 ← Atlas: unlock + liquidationCall одной tx
05:11:25  FIRE ×2                                    → revert not_liquidatable
```

**Гейт 12s ослаблять нельзя** — он не дал стрелять именно тогда, когда стрелять
было нельзя. Единственное, что подлежит починке — то, что мы выстрелили ПОСЛЕ.

---

## 3. Фиксы

### FIX-SVR-UNLOCK-ZOMBIE (`workers/svr_apply_scheduler.py`)

Applied-цена флипнулась на 2406.66 **из-за unlock'а Atlas**; scheduler увидел
смену и разбудил снайпер по позиции, которую тот же tx уже погасил.

Теперь при любом `SecondaryRoundIdUpdated` (WS-подписка и getLogs-скан) читаем
receipt этой tx, достаём из неё `LiquidationCall` и отдаём в
`process_liquidation_call_fast` (cooldown + HOT requeue) **до** wake снайпера.
Unlock без ликвидаций не блокирует ничего — легальный unlock-fire
(`stats.unlock_fired`) работает как раньше. Дедуп по tx, fail-open на ошибке RPC.

Внутри — обязательная нормализация topics/data в bytes: в строковом пути
`_extract_event_data` адрес чистится через `lstrip("0x")`, который съедает и
ведущие нули значения, и заёмщик `0x07c4e9Ff…` декодировался в мусор.

### FIX-NH-BASELINE (`workers/svr_apply_scheduler.py`)

`_check_one` в newHeads-треде писала applied-store, но не трогала
`pending[asset]` — baseline оставался доапплайным, и каждый следующий newHead
снова видел «цена сменилась»: повторный `getAssetPrice` (+5 вызовов LST для
WETH), повторный `notify_update`, повторная печать.

Замер за сутки 22.08: **65 904** строки `APPLIED(nh)` против **2 930** настоящих
`APPLIED`, burst'ы до 20 подряд на одно применение, пики 387/мин.

Побочный эффект тяжелее самого спама: пока эти `eth_call` висели в executor'е,
`await gather(...)` не давал вызвать `ws.recv()` → сообщения
`SecondaryRoundIdUpdated` копились в сокете. В проливе unlock 05:11:24
залогирован только в **05:11:51** (−27s), LINK-unlock 05:11:39 → в 05:12:16
(−37s). Именно поэтому WS-путь ловит лишь ~8% unlock'ов (`nh_unlock` 23 против
294 через getLogs).

Теперь: apply закрывается через общий `_commit_applied_flip` (store + clear
uncertain + clear window + `pending.pop`), диспатч через `create_task` вместо
inline-`await`, `_inflight` не даёт наслаивать вызовы по одному активу.
Побочно — `pending` теперь снимают два треда, поэтому чтения в главном цикле
переведены на `.get()`/`list()`.

### FIX-REVERT-CLAIM-GAP (`services/receipt_collector.py`)

RC-B3 снимает claim (`clear_execution`) ДО `_classify_revert`, а тот делает до
2 RPC (~0.3–0.5s). Финальный cooldown ставится только ПОСЛЕ классификации → в
зазоре заёмщик свободен, и следующий тик стреляет второй раз:

```
05:11:25  FIRE 0x07c4e9Ff tx=55c07cc9  HF=0.9984
05:11:25  RECEIPT_CLASSIFIER raw=0x930bb771     ← claim снят, cooldown ещё не стоит
05:11:25  FIRE 0x07c4e9Ff tx=0feb4d33  HF=0.9959   ← дубль
05:11:25  REVERT reverts=1 cooldown=10s
```

Ставим провизорный cooldown (`_CLASSIFY_GUARD_COOLDOWN_SEC = 1.5s`, `max()` с
существующим) сразу на входе в revert-ветку; ветка REVERT→RETRY снимает его
явно, чтобы ретрай выстрелил следующим тиком.

---

## 4. Тесты

`tests/test_svr_unlock_zombie.py` — 10 тестов на реальных данных блока 497099547:
инвалидация ликвидаций из unlock-tx, чистый unlock ничего не блокирует, чужой
контракт игнорируется, дедуп по tx, fail-open на ошибке RPC, bytes-хэш из WS,
закрытие pending при флипе, cooldown стоит в момент `clear_execution`, retry не
заперт своим же guard'ом.

Проверено, что тесты падают без фиксов. Baseline сьюта (4 pre-existing падения:
2 × `TestHappyPath::test_live_mode_*`, 2 × `test_morpho_discovery`) не изменился:
**429 passed, 4 failed**.
