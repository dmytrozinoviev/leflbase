# Аудит: ws_lead stuck (wstETH/rETH/weETH) — рецидив класса BUG-WS_LEAD_LST

**Дата:** 2026-06-11
**Триггер:** TG-пуши `🩺 ws_lead stuck: wstETH/rETH/weETH lead=38622ms дольше 121s — gate 16 блокировал fires` (watchdog FIX-1.5, добавлен 2026-06-10 в `2a0d4156`).
**Срабатывания за сутки:** 12:59 (lead≈30.0s), 13:07 (≈30.1s), 14:01 (≈3.8s), 16:09 (≈38.6s). Всегда все три LST одновременно (разброс 7–37ms), всегда re-confirm OK.

---

## TL;DR

Watchdog исправен — он раз за разом ловит **живой баг**. Корень: монотонный guard
`_oracle_round_id` в `update_oracle_price()` смешивает два несовместимых пространства
roundId (proxy `phase<<64|round` ≈ 3.7e19 от HTTP-poll/force_fetch против aggregator
round ≈ 1.6e5 от WS/getLogs/sentinel). После первого же HTTP-цикла (секунды после
старта) **все WS/getLogs/sentinel-записи oracle_price_cache молча отвергаются
навсегда**. Из-за этого WS-пересчёт composite LST мёртв, composite-цены LST обновляются
только HTTP-poll'ом (раз в 300s), и каждый такой пересчёт создаёт ложный `ws_lead`,
который никто не сбрасывает до следующего WETH-раунда → gate 16 hard-block на LST-fires
до нескольких минут — ровно класс пролива 06-05 (~$115k за утро).

---

## Механика (по коду)

- `ws_lead(asset) = _oracle_updated_ts[asset] − _onchain_round_seen_ts[asset]`
  (`cache/price_cache.py:192`). t_ws бампается при **изменении значения** в
  oracle_price_cache; t_chain — только HTTP-подтверждёнными источниками
  (ARCH FIX 2026-05-26).
- Gate 16 (`workers/sniper_gates.py:1370-1380`): `hf < 1.005` и `lead > 1000ms`
  (`WS_LEAD_HARD_BLOCK_MS`, config.py:1334) → `ws_lead_hard_block`, fire запрещён.
- Watchdog (`workers/oracle_tx_worker.py:210-275`): lead>1000ms дольше 120s →
  принудительный `latestRoundData` re-confirm + TG.

## Таймлайн инцидента 16:09:49 (журнал Ohio, PID 1101363)

| Время | Событие |
|---|---|
| 16:06:51 | WETH round 161338 подтверждён (`[ORACLE_TX] WETH round=161338`); BUG-WS_LEAD_LST-синк ставит t_chain(LST)=16:06:51 |
| ~16:07:30 | HTTP-poll цикл пересчитал composite LST по WETH=1645.61 (прошлый цикл считал по ~1641) → значения изменились → **t_ws(LST)=16:07:30, t_chain не синкается** |
| 16:07:30→16:09:49 | WETH-раундов нет (пауза в каскаде) → lead заморожен на 38.6s |
| 16:09:49 | Watchdog: 121s > порога → алерт + re-confirm OK. В том же тике приходит WETH round 161339 |

В stuck-окне жил кандидат `0x4B9859dF weETH/WETH hf=1.0020 profit=$20,900` — при
пробое hf<1.0 fire был бы заблокирован. Нарушение основного принципа
(«брать все ликвидации, стрелять первыми»).

---

## Находка №1 (P0, КОРЕНЬ): namespace-коллизия round_id

`update_oracle_price()` (`cache/price_cache.py:107-112`) получает round_id из двух
пространств:

| Источник | Пространство | Пример (WBTC) |
|---|---|---|
| HTTP-poll `latestRoundData` (price_worker.py:1142), force_fetch (:718) | proxy: `phase<<64 \| aggRound` | 36893488147419219624 (= phase 2, round 116392) |
| WS AnswerUpdated, getLogs, sentinel receipt (price_worker.py:837, oracle_tx_worker.py:596, sniper_oracle.py:466/611/1069/1269) | aggregator round | 116393 |

Первый HTTP-цикл записывает proxy-round → все последующие aggregator-round записи
отвергаются как stale (116393 < 3.7e19) **навсегда**.

**Доказательства из журнала 16:07:15:**
`[PRICE] force_fetch WBTC: $62740.6324 round=36893488147419219624 (prev=$62635.3554)`
— кэш WBTC протух на 0.17% в разгар движения; следующий
`[ORACLE_TX] WBTC round=116393` молча отвергнут.

**Последствия:**
1. В `price_worker._handle_log` отвергнутая WETH-запись делает `return`
   (`price_worker.py:838-839`) ДО пересчёта composite (`:868-871`) → **WS-пересчёт
   wstETH/rETH/weETH мёртв**. Composite живёт на HTTP-poll (300s, `_HTTP_POLL_SLOW`).
2. oracle_price_cache USD-фидов держится только на calldata-decode sequencer_feed
   (`round_id=None`, value-dedup) + HTTP-poll. При неудачном декоде (shared forwarder,
   72% чужих) кэш тухнет до 300s.
3. `notify_update()` из WS-пути не вызывается (тот же return) — потеря резервного
   канала пробуждения при отвале sequencer feed.

Guard приехал из v2 (BUG-83-FOLLOWUP-1, 2026-05-16, до рефактора v3) — жил ~месяц.

## Находка №2 (P0): t_chain(LST) синкается только в 2 из 5 WETH-confirm путей

Синк LST при подтверждении WETH (фикс BUG-WS_LEAD_LST от 2026-06-05) был только в:
- `oracle_tx_worker._process_oracle_log` (:577-588)
- `sniper_oracle.oracle_logs_loop` (:1059-1068)

Отсутствовал в:
- `_oracle_poll_sentinel` (sniper_oracle.py:622) и `_oracle_poll_and_fire` (:467) —
  sentinel подтверждает раунд на ~8s раньше ORACLE_TX (16:09:49 vs 16:09:57) →
  лишние секунды hard-block на LST сразу после WETH-раунда;
- HTTP-poll WETH-ветка (price_worker.py:1147-1158) — наоборот САМА создаёт ложный
  lead (пересчёт composite без синка t_chain) — именно она дала 16:07:30;
- `force_fetch` WETH (price_worker.py:725).

## Находка №3 (P1): gate 16 не различает corr-пары

Для weETH/WETH HF ratio-инвариантен (USD WETH сокращается), corr-ветка имеет
собственные строгие ws_lead-гейты (`corr_ws_prefire_block`,
`corr_coll/debt_ws_unconfirmed`, on-chain ratio guards). Gate 16 поверх них блокирует
**в том числе Phase 0 pre-event corr fires** (PRE_EVENT_FIRE_CORR — путь с лучшим hit
rate 6.7% на проливе 06-05), для которых стрельба в pending-окно — осознанный дизайн
с depth-guard'ом.

## Находка №4 (P2): загрязнение confirmed_price

Watchdog re-confirm (oracle_tx_worker.py:247) и LST-синк передают
`confirmed_price = ratio × get_oracle_price("WETH")`, где WETH может быть pending
calldata-значением → лёгкое загрязнение Gate 12b
(`_last_http_confirmed_price`).

---

## Фиксы (этот же день)

1. **FIX-ROUND-NS (P0)** — `cache/price_cache.py`: round_id нормализуется к
   aggregator-пространству (`& (2^64−1)`); guard отвергает только «близкие» откаты
   (gap < 10 000 раундов), большой откат = апгрейд агрегатора (phase bump, раунды
   начинаются заново) → принять как reset.
2. **FIX-WETH-LST-SYNC (P0)** — `confirm_weth_derived_round_seen()` в price_cache:
   единый хелпер (set_onchain_round_seen + notify_update для wstETH/rETH/weETH,
   confirmed_price = ratio_global × подтверждённый WETH; ratio-getter регистрирует
   price_worker). Вызывается из ВСЕХ 6 WETH-confirm путей: _process_oracle_log,
   oracle_logs_loop, _oracle_poll_sentinel, _oracle_poll_and_fire, HTTP-poll WETH,
   force_fetch WETH.
3. **FIX-G16-CORR (P1)** — gate 16 пропускает hard-block/PASS_RISKY только для
   `_is_corr and _pre_event_fire` (Phase 0 corr) — единственный corr-путь, реально
   достигавший gate 16 с lead>1000 (обычные corr-fires при lead>0 блокируются раньше
   собственными corr-гейтами). Поведение non-corr и не-pre-event не меняется.
4. **FIX-WSL-CONFIRMED-WETH (P2)** — watchdog и хелпер используют
   `get_last_http_confirmed_oracle_price("WETH")` с фолбэком на кэш.
5. **Реордер round_seen в HTTP-путях** — в `force_fetch` и `_http_price_worker`
   `set_onchain_round_seen` (+ LST-синк для WETH) перенесён ДО accept-гейта
   `update_oracle_price`: после FIX-ROUND-NS reject стал рутинным («раунд уже в
   кэше от WS»), но latestRoundData всё равно подтверждает раунд on-chain —
   ws_lead обязан обнуляться. До фикса эти пути «принимались» всегда только
   благодаря отравлению namespace.

Тесты: `tests/test_ws_lead_lst_audit.py` (namespace-guard: proxy→WS, stale, reset;
хелпер: сброс lead, confirmed_price=ratio×WETH).

## Что осознанно НЕ трогали

- Ratio-ветки LST в `_process_oracle_log`/`oracle_logs_loop` по-прежнему берут WETH из
  кэша для composite_usd (согласованность кэша важнее микро-загрязнения 12b; ratio там
  on-chain подтверждённый).
- Watchdog оставлен как страховочная сетка (пороги без изменений) — после P0-фиксов
  должен замолчать; если снова заговорит — это сигнал нового источника t_ws-бампов.
