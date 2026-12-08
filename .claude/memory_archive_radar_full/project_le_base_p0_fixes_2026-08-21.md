---
name: project-le-base-p0-fixes-2026-08-21
description: "le-base: P0-1/P0-2 из ревью 21.08 закрыты в коде и НЕ задеплоены на Virginia; P0-3 ждёт перевода ETH"
metadata: 
  node_type: memory
  type: project
  originSessionId: 5d79d0fa-58d2-4192-ba3b-53343095aaf1
  modified: 2026-08-21T13:07:57.142Z
---

**2026-08-21 (вечер).** По ревью [[project-le-base-execution-review-2026-08-21]] закрыты
**P0-1 и P0-2**, по **P0-3** сделана только кодовая (наблюдаемая) часть.
🔴 **Правки лежат ЛОКАЛЬНО в рабочем дереве — на Virginia НЕ задеплоены** (решение
пользователя: катить вместе с пополнением операторов, чтобы одним рестартом получить
и покрытие, и способность подписывать). Прогон: **545 passed** против baseline 527;
те же 4 предсуществующих падения (`test_census_*` — в `morpho_census_api` нет
`_fetch_borrowers`; 2 × `TestHappyPath`).

**P0-1 (эвикшен fail-closed).** `MorphoPositionsFetcher.fetch_multi_user_positions_ex()`
отдаёт `(best, unreadable)`; старый метод делегирует (интерфейс адаптера не тронут).
Аналогично `active_borrowers_ex() → (active, unread)`. Читаемость рынка — новый
`_market_state_readable()`: нужен и декод `market()`, и `oracle.price() > 0`.
Потребители: `morpho_scan_worker._scan`, `morpho_attack_refresh`, `morpho_discovery._evict_closed`
(`closed = checked − active − unread`). Пустой реестр рынков → нечитаемы все.
Важный нюанс: прочитанный рынок с `totalBorrowShares==0` остаётся «пусто» — иначе fail-closed
превратился бы в вечно растущий вотчлист.

**P0-2 (гарантия покрытия admission).** Курсор по списку из `set` заменён очередью по времени
последнего скана `_adm_seen: {borrower → epoch}` + `heapq.nsmallest` по `(last_seen, addr)`.
Штамп ставится ТОЛЬКО при успешном фетче (через счётчик `_stats["fetch_errors"]` до/после),
иначе упавший срез уехал бы на полный круг. `_prune_adm_seen` не даёт словарю течь в gen2.
Стоимость `nsmallest(300, 57k)` ≈ 5 мс/тик.

**Что смотреть в heartbeat после деплоя** (`[MORPHO_REFRESH]`):
`adm_queue=<N> (never=<n>, lag=<sec>, cycle≈<min>)` — `lag` есть фактический возраст самого
старого элемента среза, то есть измеренная гарантия; и `evict_held=<N>` — сколько раз эвикшен
удержан из-за нечитаемого состояния. Если `evict_held` растёт быстро, а `evicted` почти нет —
RPC-пул плох, но позиции больше не теряются.

**P0-3 — открыт, нужен перевод ETH.** Ончейн подтверждено 21.08: `0x1C137093`, `0x3F41272b`,
`0xEdbd00e5`, `0x1cD78507` — по **0.0004 ETH**, owner `0x567E0065` — 0.001153, baseFee 0.005 gwei.
Нужно 0.02–0.05 ETH на каждый из четырёх. Отдельно вскрылось, **почему алерта не было**:
`OPERATOR_LOW_ETH=0.0002` (понижен 13.08 против спама) — 0.0004 его не пробивает никогда.
Добавлены `cache.gas_cache.max_signable_profit_usd()` (обратная к `get_fire_fee_params_wei`:
0.0004→≈$11, 0.0125→≈$358 при ETH≈$4300), `config.OPERATOR_TARGET_PROFIT_USD=200` и второй
TG-алерт «Operator газ-потолок» в почасовой проверке `sniper_loop`.
После пополнения — вопрос про `MORPHO_RBF_ENABLED` ([[feedback-remind-enable-morpho-rbf]]).

Дальше по документу: P1 — телеметрия (`liq_gate_skips` из `morpho_gate`, `missed_liquidations`
из `morpho_discovery`), потом P1 — триггер по курсу вместо двух USD-фидов (E4).
