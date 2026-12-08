---
name: project-v3-review-round2-2026-09-29
description: "v3 Arbitrum ревью раунд 2 (29.09): 4/5 кошельков не могут отправить tx (3M газа × пол 0.5 gwei), тень E8a 100% TypeError, путь SVR-разлока на arb1 (47/47 unlock-liq not found), потолок 3/тик в крах"
metadata:
  node_type: memory
  type: project
  originSessionId: e04c3477-eef9-4c1d-8f77-0cc1e47b04b9
  modified: 2026-09-29T05:43:57.083Z
---

Документ: `liquidation_engine_v4/docs/2026-09-29_V3_ARBITRUM_REVIEW_ROUND2.md` (сессии G0–G5). Прод `ed81a6b0`, окно 7.5 ч после деплоя E.

- 🔴 G0: `GAS_FIRE_FLOOR_WEI=0.5 gwei` × `ARB_GAS_LIMIT_LIQUIDATION=3M` = узел требует 0.0015 ETH на кошельке; основной/KEY1/KEY3/KEY4 ~0.0011–0.0012 → `insufficient funds` (проверено eth_call). Первый выстрел тика — основной кошелёк. Ручной перевод 0.01 ETH на le-base KEY_1 28.09 22:02 занял nonce 3206 движка. ✅ G0 сделан 29.09 06:38 UTC: владелец пополнил до 0.0021–0.0026 (НЕ до 0.004), 5/5 полос проходят eth_call 3M×0.5 gwei; рестарт → nonce 3211. Запас узкий: KEY3 падает при подписи >0.70 gwei (база >0.35) — до G1 пополнять при <0.002.
- 🔴 E8a: `pos.pre_calldata` — bytes → json.dumps TypeError, все 1445 skipshadow = rpc_fail. Фикс в `sim_gate.build_batch` в рабочем дереве закоммичен ce877cc8, на прод НЕ выкачен (едет с G1). E6 ⏸ на паузе.
- ✅ G1 код 29.09 (НЕ выкачен): `services/lane_fitness.py` — полоса с balance < 3M × цена подписи × 1.2 вон из ротации (все годны/все негодны = как было), батч основного → одиночные, `insufficient funds` от узла = негодна до пополнения, `[LANES]` + TG с суммой; sim шлёт gasPrice (вердикт `revert funds`). Флаги `ARB_LANE_FITNESS`, `ARB_SIM_WITH_GAS_PRICE` → true в окне. Узлы publicnode/pokt/tenderly/arb1 проверены: текст `insufficient funds` одинаков (коды разные). Тесты 1035 passed. ДЕПЛОЙ — один, после всех G (решение владельца).
- 🔴 SVR-разлок: `svr_apply_scheduler` читает arb1 (отстаёт 2–4 блока): receipt tx разлока not found 47/47 (FIX-SVR-UNLOCK-ZOMBIE мёртв), baseline=None → коммит старой цены как APPLIED, раунд из getLogs p90 2 с, uncertain 70%. ✅ G2 код 29.09 `8037af0a` (НЕ выкачен): флаги `ARB_SVR_FRESH_READS` (eth_call/receipt по тому же WS на ЯВНОМ номере блока головы/лога, receipt 3 попытки + UNLOCK_LIQ_UNKNOWN-кулдаун, flip = цена раунда или ≠ baseline/store, цикл на узлах E2d, бутстрап на arb1 — publicnode 403 на 9M блоков) и `ARB_SVR_ROUND_FROM_FEED` (раунд из calldata фида, getLogs подтверждает; медиана фида = AnswerUpdated 9/9 проверено) → оба true в окне. Тесты 1057 passed.
- 🟡 Крах: MAX_TX_PER_TICK=3, score насыщается на $50 + кандидаты обрезались до 10 ДО сортировки. ✅ G3 код 29.09 `71632576` (НЕ выкачен): `ARB_TICK_PROFIT_RANK` (все → ключ прибыль без потолка → кап), `ARB_TICK_PARALLEL` (gather по годным полосам, в пачке полосы РАЗНЫЕ — reset_nonce при двух tx одной полосы = дырка; потолок max(3,K)/агрессия max(6,2K)), строка `[TICK]`. Стенд `scripts/g3_tick_replay.py` на эталоне E2c: за капом $5.7k→$2.8k / агрессия $2.1k→$0.6k; ранжирование само ≈ нейтрально. Тесты 1075 passed. Перед деплоем — полосы ≥0.004 (расход ×2 в крах).
- ✅ G4 код 29.09 `38bccab4` (НЕ выкачен): флаг `ARB_LIQ_PARAMS_FROM_CHAIN` → true в окне. LT/бонус залога из цепи: база `getReserveConfigurationData` (кэш 6 ч) — **whitelist отстал: WBTC бонус 7% (конфиг 5%), LINK 10% (7.5%)**; e-mode всех категорий (признак acc[3] ≠ взвешенного базового LT, 0 RPC обычным) — в вотчлисте прода e-mode у 47 из 78 позиций HF<1.1 (стейблы кат.1, WETH/WETH кат.2 — бонус 1%, не 5%); Gate 1 — бонус позиции. Стенд `scripts/g4_pair_replay.py` (+ `--live`): бонус=цепь 838/994→994/994. §3.6 выбор пары — ЗАМЕР, код не делаем: 96.5% премии достижимого рынка — та же пара, что у победителя. Стенд E2b/E2c уже брал бонус из цепи. Тесты 1089 passed.

**Why:** все эти дефекты невидимы без файра — тень sim идёт без gasPrice, тесты мокают simulate_aio. Связано: [[feedback-enabled-feature-must-produce-rows]], [[project-v3-arbitrum-full-review-2026-09-28]].
**How to apply:** при любой смене лимита газа/пола gasPrice — проверять `balance ≥ gasLimit × fire gasPrice` для каждой полосы; чтения пути разлока — только со свежего узла.

**G5 ✅ код 29.09, коммит `8c46c4c6`, не выкачен.** Флаги `ARB_SAME_ASSET_TCROSS`, `ARB_CORR_PREFILTER_E3`, `ARB_QUOTE_NEG_CACHE`.
Находки: «горячесть» seed задавал `ratio ≥ 0.997` без верхней границы (не HF<1.004); префильтр корр-пар надо резать по условию
гейта (E3-HF ≥ 1), а не по буферу — киты внутри буфера и по E3. Все G по коду закрыты; сводка флагов окна деплоя — документ §4.7.
**How to apply:** следующий шаг — общий деплой G (решение владельца), до G3 пополнить полосы ≥ 0.004 ETH.

## 🚀 Общий деплой G — 29.09 12:07:53 UTC
Код `8c46c4c6`, тег `prod-2026-09-29-G` (откат — `prod-2026-09-28-E`), 10 флагов §4.7 в конце `.env`. G3 включён БЕЗ пополнения полос до 0.004 — решение владельца (балансы 0.0021–0.0026, need 0.0018). Первые 16 мин: `[LANES]` 5/5 ok; тень E8a TypeError 0 → отсчёт 7 сут E8a/E2 enforce с 12:07; G2 not found 47/47→0, feed_confirmed 36/36; 🔔 unlock_liq_unknown 1/1 nh_unlock — следить. Приёмка G — через 24 ч (§4.2–§4.6, факт окна §4.8).
