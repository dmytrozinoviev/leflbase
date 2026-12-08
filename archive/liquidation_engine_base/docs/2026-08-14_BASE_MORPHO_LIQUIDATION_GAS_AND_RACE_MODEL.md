# Base / Morpho — газ, реверт и гонка за ликвидацию

**Дата исследования:** 2026-08-14  
**Область:** liquidation engine Base, протокол Morpho Blue  
**Связанный документ:** [`fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md`](fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md), C1 и блок «Готовность к бою».

---

## Короткий вывод

На Base ликвидация — **не только гонка по latency** и не гарантированный FIFO. Это
динамический Flashblock priority-gas auction:

1. транзакция должна успеть попасть в mempool текущего Flashblock;
2. среди транзакций, которые ещё не были закоммичены в этот Flashblock, более высокий
   `maxPriorityFeePerGas` получает приоритет;
3. если более дешёвая транзакция уже закоммичена, пришедшая позже дорогая транзакция её
   не вытесняет — она попадает следом либо в следующий Flashblock.

Следовательно, **latency определяет, в какое 200 ms окно мы попали, а priority fee —
нашу конкурентоспособность внутри этого окна.** У Base нет публичного pending-mempool,
поэтому нельзя надёжно увидеть все проигравшие ставки до inclusion.

Официальное подтверждение модели:

- [Base Flashblocks FAQ](https://docs.base.org/base-chain/flashblocks/faq): транзакции
  упорядочиваются по fee в момент выбора, но динамический mempool намеренно может нарушить
  строгий fee-order ради latency;
- [Base: troubleshooting transactions](https://docs.base.org/base-chain/network-information/troubleshooting-transactions):
  при спросе транзакции конкурируют priority fee; Flashblock preconfirmation ≈200 ms;
- [Base L2 Execution Engine](https://docs.base.org/base-chain/specs/protocol/execution/index):
  с sequenced tx взимаются priority fee, base fee и L1-cost fee.

---

## За что именно платит отправитель

Для включённой транзакции реальный расход ETH кошелька:

```text
total_fee_wei = gasUsed × effectiveGasPrice + l1Fee

effectiveGasPrice = baseFeePerGas_at_inclusion + actual_priority_fee
```

Где:

- `baseFeePerGas` — обязательная L2 base fee;
- `actual_priority_fee` — наш bid секвенсеру, главный управляемый рычаг в гонке;
- `l1Fee` — плата за публикацию данных транзакции на Ethereum; зависит от размера
  подписанной tx и L1 DA-параметров;
- `gasUsed`, а не `gasLimit`, — реально израсходованный execution gas.

Для type-2 tx `maxFeePerGas` **не является оплатой**. Это верхний допустимый потолок:

```text
maxFeePerGas = baseFee × headroom + maxPriorityFeePerGas
```

Неиспользованный headroom не списывается. Но нода проверяет, что на кошельке хватает
баланса под `gasLimit × maxFeePerGas`; это резерв при admission, а не фактический расход.

---

## Что происходит с деньгами в каждом исходе попытки

| Исход | Есть on-chain fee? | Что именно теряем / получаем |
|---|---:|---|
| Гейт отсеял возможность до broadcast (`confirm`, прибыль, маршрут, dry-run) | Нет | Только off-chain RPC/инфраструктурные расходы; ETH не списывается. |
| Tx отправлена, но не включена и заменена/протухла | Нет, пока нет inclusion | ETH за execution не списывается. Нужно следить за nonce: следующая tx того же EOA не обгонит незакрытый nonce. |
| Tx включена и ликвидация успешна | Да | Платим `gasUsed × effectiveGasPrice + l1Fee`; получаем экономический результат ликвидации, из которого уже вычтены flash premium, swap fee и slippage. |
| Tx включена, но ревертится до/во время ликвидации | Да | Платим весь газ, потраченный **до** `revert`, плюс `l1Fee`; дохода нет. Чем глубже контракт дошёл по пути, тем обычно дороже реверт. |
| Конкурент успел: наша tx включена после его ликвидации и Morpho отвечает `position is healthy` | Да | Это обычная проигранная гонка: плата за газ остаётся у Base, прибыль равна нулю. |
| Конкурент сделал лишь частичную ликвидацию | Зависит | Morpho допускает partial liquidation. Наша tx может всё ещё успешно ликвидировать остаток, если позиция остаётся нездоровой; правило «ровно один победитель» неверно. |

### Важное про flash loan и реверт

Наш путь — одна атомарная транзакция: контракт берёт Aave flash loan, вызывает
`MORPHO.liquidate`, делает swap и возвращает flash loan. Если любая часть ревертится,
откатываются **все** изменения состояния: ликвидация, swap и flash loan не состоялись,
flash premium не удерживается. Но execution gas, уже сожжённый до `revert`, не
возвращается — именно это и есть цена неудачного fire.

---

## Наблюдаемая оплата на реальных Morpho Liquidate в Base

Выборка: 25 последних успешных `Liquidate` Morpho Blue, прочитанных из chain logs и
receipts 2026-08-14. Это **успешные** tx, поэтому выборка показывает реальные выигравшие
ставки, но не все проигравшие/replaced tx. В ней видны два режима:

- спокойный: tip порядка `0.001–0.006 gwei`, комиссия — центы;
- конкурентный: найденные tip `2.00`, `4.05`, `4.93`, до `5.354154 gwei`;
  на сложной tx это уже тысячные ETH, то есть десятки USD при обычной цене ETH.

| Реальная tx | Gas used | effective price | Priority fee | L2 execution fee | L1 fee | Итого ETH |
|---|---:|---:|---:|---:|---:|---:|
| [routine](https://basescan.org/tx/0x4955179c4a2a2d40e14887e8cb0abba1bfac2dbead3bcb19726696a83e1c2ccc) | 573,762 | 0.007088466 gwei | 0.002 gwei | 0.000004067943368048 | 0.000000000850938956 | 0.000004918794307004 |
| [конкурентная](https://basescan.org/tx/0xd96adb401350a03c88f74cac2518aae36fc49647d28f8006a0c307cdd3af022c) | 385,644 | 2.005971418 gwei | 2.000000 gwei | 0.000773593448828269 | 0.000000002607305077 | 0.000773596056133346 |
| [агрессивная](https://basescan.org/tx/0xedb0d9e1efd6ed40878fb50b95223b558e8b5c531371bfbd41f6b47cdc695da4) | 1,724,098 | 5.361940645 gwei | 5.354154060 gwei | 0.009244517641233112 | 0.000000006499069902 | 0.009244524140303014 |

`l1Fee` в приведённых receipts мал по сравнению с L2 execution fee, однако его нельзя
считать всегда нулевым: он меняется с calldata и параметрами DA.

---

## Понятные сценарии для нашего движка

Ниже — арифметика оплаты, а не прогноз цены ETH. Для перевода в USD надо умножить ETH
на актуальную цену WETH/ETH в момент inclusion.

### 1. Обычная спокойная попытка — успех

Условно: `gasUsed = 574k`, base fee `0.0051 gwei`, tip `0.002 gwei`, L1 fee ≈
`0.000000001 ETH`.

```text
execution = 574,000 × (0.0051 + 0.002) gwei ≈ 0.000004075 ETH
total     ≈ 0.000004076 ETH
```

Это близко к первой tx из таблицы. Успех означает, что эта комиссия вычитается из
результата сделки наряду с flash premium, swap fee и slippage.

### 2. Мы проиграли конкуренту, но реверт ранний

Условно: конкурент уже сделал позицию здоровой; наша tx включилась с tip `5.354 gwei`,
но дошла только до ранней проверки и сожгла `100k` gas.

```text
execution ≈ 100,000 × 5.362 gwei = 0.0005362 ETH
total     ≈ 0.0005362 ETH + l1Fee
profit    = 0
```

Даже при ревёрте газ оплачивается. Но это дешевле полного пути, потому что `gasUsed`
ниже. Значение 100k здесь иллюстративное: реальное зависит от точки ревёрта.

### 3. Мы проиграли после входа глубже в flash/swap путь

Условно: тот же effective price `5.362 gwei`, но реверт случился после `600k` gas.

```text
execution ≈ 600,000 × 5.362 gwei = 0.0032172 ETH
total     ≈ 0.0032172 ETH + l1Fee
profit    = 0
```

Flash loan и swap откатились, поэтому нет удержанного flash premium или купленного
актива; остаётся только газовый расход. Это сценарий, из-за которого race-loss на Base
нельзя считать фиксированными несколькими центами.

### 4. Мы сознательно ставим максимальный configured bid

Сейчас максимум `GAS_TIP_MAX_WEI = 50 gwei`, лимит Morpho `MORPHO_GAS_LIMIT = 1.4M`.
Если tx действительно израсходует весь лимит при base fee ≈`0.005 gwei`:

```text
actual execution fee ≈ 1,400,000 × (50 + 0.005) gwei
                     ≈ 0.070007 ETH
total                ≈ 0.070007 ETH + l1Fee
```

Это **худший ceiling фактической execution-оплаты**, если cap реально достигнут; не
обычная цена. При подписи кошелёк должен иметь примерно этот объём под admission,
поскольку `maxFeePerGas = baseFee × 3 + tip`.

---

## Как это уже заложено в движке

### До отправки

1. `MorphoAdapter.estimate_net_profit_usd()` вычитает swap fee, оценку slippage,
   Aave flash premium и оценку gas.
2. Оценка gas сейчас берёт `MORPHO_GAS_LIMIT × get_gas_price()`; это цена base gas
   из cache, без L1 fee и без будущего priority tip.
3. `cache.gas_cache.get_fire_tip_wei()` выделяет на tip до `15%` от оценённой прибыли,
   с floor `0.002 gwei` и cap `50 gwei`.
4. Type-2 поля: `maxPriorityFeePerGas = tip`,
   `maxFeePerGas = baseFee × 3 + tip`.

Следствие: рассчитанная `expected_profit` — это прибыль **до фактического tip**. В
комментарии к коду это намеренно трактуется как прямой вычет до 15%: после победы
фактическая прибыль должна быть уменьшена на `gasUsed × actual_priority_fee` и L1 fee.

### После inclusion / receipt

`services/receipt_collector.py` берёт `receipt.effectiveGasPrice` и пишет в БД:

```text
gas_cost_usd = gasUsed × effectiveGasPrice × ETH_USD
```

Это правильно учитывает фактически уплаченные base fee + tip и используется как для
успешных tx, так и для ревертов. Но в текущем коде **`receipt.l1Fee` к `gas_cost_usd`
не прибавляется**. Поэтому БД/kill switch немного занижают фактический расход ETH
кошелька. В исследованной выборке отклонение небольшое, но формула для корректного
учёта должна быть:

```text
gas_cost_usd = (gasUsed × effectiveGasPrice + l1Fee) × ETH_USD
```

### Защита от серии проигранных гонок

Классификатор относит Morpho `"position is healthy"` к `not_liquidatable`; конкурента
он ищет по событию Morpho `Liquidate`. Такие попытки не идут в технический
`MAX_DAILY_LOSS_USD`, поскольку сами по себе не означают баг контракта.

Но это не значит «потери игнорируются»: для первого live-run
`MAX_DAILY_RACE_LOSS_USD = $50` суммирует их отдельно. При превышении лимита kill
switch ставит soft pause на 45 минут.
Иными словами, реверт в гонке **платный, логируется и учитывается в отдельном risk cap**.

### Консервативный режим первого live-run

С 2026-08-14 безопасные дефолты изменены. Они применяются без env-переопределения:

| Ограничитель | Значение | Что останавливает |
|---|---:|---|
| `MAX_CONSECUTIVE_REVERTS` | 5 | Пять последовательных технических ревёртов → soft pause на 5 минут. `not_liquidatable`/`competitor` сюда не входят. |
| `MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER` | 1 | Каскад **не** удваивает порог: лимит остаётся пятью, пока его не поднимут через env после live-замеров. |
| `MAX_DAILY_LOSS_USD` | $50 / 24h | Технические ревёрты (ошибка контракта, swap и т.п.) → soft pause на 45 минут. |
| `MAX_DAILY_RACE_LOSS_USD` | $50 / 24h | Включённые проигранные гонки (`not_liquidatable`/`competitor`) → отдельный soft pause на 45 минут. |

Это лимиты **по учтённому `gas_cost_usd`**, а не гарантия абсолютного лимита ETH:
проверка выполняется maintenance-loop раз в ~10 секунд, а `l1Fee` пока не добавлен к
этому полю. Практически они не дадут бесконечно жечь газ, но за короткое окно между
двумя проверками могут успеть включиться несколько уже отправленных tx.

После набора чистой статистики пороги можно расширить только через env:

```dotenv
MAX_CONSECUTIVE_REVERTS=10
MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER=2
MAX_DAILY_LOSS_USD=100
MAX_DAILY_RACE_LOSS_USD=100
```

---

## Операционный вывод

1. Не возвращаться к legacy/FIFO-предположению: type-2 и bid через priority fee нужны.
2. `50 gwei` — аварийный cap, не «нормальная текущая ставка». В проверенной выборке
   максимум был `5.354154 gwei`; нормальная ставка часто была на три порядка ниже.
3. Перед боевым запуском нужен live measurement именно наших `not_liquidatable` /
   `competitor` receipts: отдельно `gasUsed`, `effectiveGasPrice`, `l1Fee`, причина
   ревёрта и фактический tip. Только он позволит откалибровать 15%, cap и `$300`.
4. Следующая инженерная правка для точного accounting: добавить `receipt.l1Fee` в
   `gas_cost_usd` и сохранить L1/L2 компоненты раздельно в `executions`.

---

## Проверенные исходники в репозитории

- `cache/gas_cache.py::get_fire_tip_wei`, `get_fire_fee_params_wei`;
- `config.py`: `GAS_TX_TYPE_2`, `GAS_BASEFEE_HEADROOM`,
  `GAS_TIP_PROFIT_PCT`, `GAS_TIP_FLOOR_WEI`, `GAS_TIP_MAX_WEI`,
  `MAX_DAILY_RACE_LOSS_USD`;
- `core/adapters/morpho_adapter.py::estimate_net_profit_usd`;
- `services/receipt_collector.py`: расчёт `effectiveGasPrice`, классификация race-loss;
- `core/kill_switch.py`: отдельный лимит race-loss.
