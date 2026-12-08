---
name: project-le-base-readiness-verdict-2026-08-14
description: "le-base повторный проход по коду после всех фиксов — логика готова, боевой контур нет; 5 блокеров, главный найден новый (type-2 сломал классификатор ревертов)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 46ff01db-0fa7-46ee-99ed-1e9e2d27519e
  modified: 2026-08-14T18:26:22.128Z
---

2026-08-14 (вечер), после закрытия B1–B4/C1–C2/D1–D4 сделан повторный сквозной проход по коду `liquidation_engine_base` (коммит `81532ed3`). Вердикт: **логика ликвидации готова, боевой контур — нет**. Полный разбор — финальный блок «🎯 ГОТОВНОСТЬ К БОЮ» в `docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md`; пайплайн-документ `docs/2026-08-14_PIPELINE_ACTUAL.md` обновлён под фиксы.

Пять блокеров (не деньги — гигиена, кроме серверного):

1. 🔴 **C1 отменил D1.** `_classify_revert` фильтрует ключи tx под legacy type-0 и оставляет `gasPrice` рядом с `maxFeePerGas` → geth отвергает реплей (`-32602 both gasPrice and (maxFeePerGas…) specified`, **проверено на живой type-2 tx Base**). Любой Morpho-реверт → generic `revert` → снова кормит kill switch и `MAX_DAILY_LOSS_USD`. Фикс = добавить `"gasPrice"` в исключаемые ключи.
2. 🔴 **Операторы не могут подписать конкурентную ставку.** EIP-1559 резервирует `gasLimit × maxFeePerGas`; при `MORPHO_GAS_LIMIT=1.4M` и балансе 0.0004 ETH потолок ставки = 0.286 gwei → отказ ноды на любом призе дороже ≈$11. Нужно ≥0.08 ETH на кошелёк; `OPERATOR_LOW_ETH=0.0005` тоже арбитрумовский и молчит.
3. 🔴 **Ни один Morpho-воркер не под супервизией** — 7 тредов стартуют вне `_specs`, `_SUPERVISED` содержит Aave-имена. Смерть `morpho_refresh` = замороженный watchlist без алерта (класс FIX-SUPERVISE-ALL).
4. 🟠 Race-loss исключён из kill switch (FIX-2.5, калибровка Arbitrum $0.05/реверт) — под profit-tip проигранная гонка стоит $30–60, потолка нет вообще.
5. 🔴 Сервер: см. [[project-le-base-c1-c2-c4-fixes-2026-08-14]] — t3.micro throttled, код от 11–12.08 с живым B1 при `SNIPER_DRY_RUN=false`.

Проверено вживую и верно: контракт v4 `0x204Ff7DB…` (байткод есть, иммутабли MORPHO/AERODROME_ROUTER/SWAP_ROUTER/POOL совпадают, все 4 оператора `addOperator`-нуты). Тесты 463 passed / 4 доналоговых падения.

Попутно: `pre_calldata` считается для ≤400 позиций каждый цикл и **не используется никогда** (при живом confirm ветка-фолбэк недостижима) — прямой вклад в цикл 16–20s на throttled CPU. `morpho_oracle_cache` write-only. `has_swap_route` не проверяет, что loan-токен — резерв Aave (USDT/DAI в `STABLECOINS` шире резервов Base).

Порядок: фиксы №1+№3 (~10 строк) → пополнить кошельки → деплой + `PYTHONUNBUFFERED=1` → замер C4 → инстанс.

**⚠️ Статус изменился в тот же день:** всё кодовое из этого вердикта (№1, №3, №4 и «не блокеры» №6–№10) закрыто — см. [[project-le-base-readiness-fixes-2026-08-14]]. Здесь остаётся описание ПРИЧИН; открытыми остались только №2 (деньги) и №5/C3 (сервер).
