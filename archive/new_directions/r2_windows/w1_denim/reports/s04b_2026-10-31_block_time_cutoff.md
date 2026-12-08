# С4b — время блока и cutoff le-base после Denim

**Сессия:** С4b (31.10.2026) · **Направление:** [W1 Denim](../README.md) · **Статус:** ✅ код + реплей Sepolia; на прод не выкладывалось (С4c, ≈03.11)

## 1. Задача

Убрать из le-base зашитое «блок = 2 с» (`ts(n) = genesis + 2n`) там, где от него зависят N* раунда SVR, момент отправки
и цели Moonwell, — так, чтобы до метки всё считалось как раньше, а после 05.11 18:00 — по 200-мс блокам, без рестарта.

## 2. Факты с цепи (Sepolia, граница 21.10 18:00)

| блок | `timestamp` | `timestampMs` |
|---|---|---|
| 48418655 | …598 | — |
| **48418656** | …600 | …600.000 (первый Denim) |
| 48418657 | …600 | …600.200 |
| 48418661 | …601 | …601.000 |

- Первый блок Denim — следующий за последним 2-секундным, «родитель + 2 с»; дальше шаг ровно 200 мс; `block.timestamp` —
  секунды, по 5 блоков на секунду.
- **Mainnet не выровнен:** генезис 1686789347 нечётный, метка 1793901600 чётная → последний 2-с блок 53556126 (…599),
  первый Denim **53556127** — номер точный, а `timestampMs` по правилу Sepolia …601.000 (возможно …600.x). Поэтому
  якорь первого блока берётся из первого заголовка с `timestampMs` (denim_feed), до него — «родитель + 2 с».

## 3. Что сделано (код, `liquidation_engine_base/`)

| где | было | стало |
|---|---|---|
| `services/base_time.py` (новый) | — | `ts / ts_ms / t / step_sec / first_block_at / apply_block / denim_block`, `note_head` (якорь) |
| `svr_shot.block_ts / apply_block`, `t_star` | genesis + 2n, `ev + cutoff//2 + 1` | `base_time`; `t_star` с миллисекундами |
| `svr_shot.send_offset` (отправка, `_is_our_round`, лог) | −2.3 с (окно флешблоков) | N* после Denim → `SVR_SHOT_SEND_OFFSET_DENIM_SEC` −0.15 |
| `svr_apply_scheduler` | `t_star` по формуле, `latest` +0.3 с | `base_time.t`; после Denim `SVR_APPLY_LATEST_LAG_DENIM_SEC` 0.1 |
| `moonwell_worker` | `origin = head_ts − 2·head`, cutoff Dual, дрейф `//2`, подавление `/2.0`, −2.15 с | `_first_block / _block_ts / _reactive_target / _send_offset`; `MOONWELL_SEND_OFFSET_DENIM_SEC` −0.15 |
| `moonwell_gov_shadow.eta_block`, `moonwell_gov_fire` | ceil((eta−g)/2), −2.0 с | `base_time.first_block_at`; `MOONWELL_GOV_FIRE_OFFSET_DENIM_SEC` −0.1 |
| `flashblocks_feed` (FT `updatedAt`, `_fx_rel`) | genesis + 2n | `base_time` |
| `receipt_collector.ahead_ms`, `PREDICTIVE_ARM ~B+k` (печать) | `_BLOCK_TIME = 2.0` | `base_time.step_at(now)` |
| `denim_feed._on_head` | — | `base_time.note_head(n, timestampMs)` → `[BASE_TIME] якорь Denim …` один раз |

До метки результат совпадает с прежним (тест: `apply_block` = `ev + cutoff//2 + 1` для целых и дробных cutoff, сверки
B4a/MW-STREAM). Режим потока (`DENIM_MODE`) на время не влияет — время следует за цепью.

**Сдвиги отправки после Denim — оценка, не замер:** блок N* собирается между печатью N*−1 (≈ t(N*)−0.23 с; С3 — блок в
US-East за 22–35 мс до `timestampMs`) и своей (≈ t(N*)−0.03). −0.15 — середина окна; ранняя посадка в N*−1 у Morpho v5 =
MorphoSkipped (~94k газа). Свои tx на Sepolia сняты (С3), калибровка — по `[SVR_SHOT] landed` / `[MW_SHOT] verify` после 05.11.

> 🔺 **01.11 поправка (С3 §10.1, свои tx Sepolia):** окно блока T — [T−0.435; T−0.235] с, не [T−0.23; T−0.03]. Сдвиги в `.env` le-base: −0.30 (SVR, Moonwell), −0.28 (governance); дефолты `config.py` не менялись.

## 4. Результат

- Тесты: **1728 ✅** (+10: граница Sepolia, нечётный mainnet + якорь, перебор `first_block_at`/`apply_block` против
  определения на 230 блоках у метки, Moonwell, `_fx_rel`).
- **Реплей на цепи** (`scripts/base_time_replay.py`, sepolia.base.org, без якоря): 466 блоков от метки до головы
  (48418651…52595524, ≈4.18 млн блоков) — **0 расхождений** `timestamp`/`timestampMs`; N* против бинпоиска по цепи —
  **40/40** (cutoff 0…300 с, в т.ч. раунд до метки → N* после).
- Импорт `main` чистый; на mainnet сейчас `denim_block() = 53556127`, `ts_ms = 1793901601000`.

## 5. Ограничения

- Mainnet-якорь первого блока Denim — догадка до первого заголовка; ошибка ≤ 1 с влияет только на раунды, чей N* попадает
  в первые секунды после 18:00, и сама исправится первым заголовком (если поток жив).
- При `DENIM_MODE=old` после метки якорь не ставится (заголовков `timestampMs` не читаем) — остаётся «родитель + 2 с».
- Не тронуто (С4c): `morpho_gate._UNLOCK_DEPENDENT_SEC` 2.5 с («один батч с разлоком»), окна V6 (дедлайн +4 с, спрей
  +1 с — в секундах, работают), `morpho_gate` `pending`, кадровая телеметрия, исследовательские скрипты с `GENESIS`.

## 6. Дальше

С4c — `morpho_gate` (pending/батч разлока), телеметрия; выкладка в тёмную ≈03.11 (на проде до метки `base_time` даёт
прежние числа; после выкладки проверить строку `[BASE_TIME]` не раньше 05.11 18:00).
