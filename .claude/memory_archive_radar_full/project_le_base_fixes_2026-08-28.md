---
name: project-le-base-fixes-2026-08-28
description: le-base 28.08 — весь код-периметр фиксов пролива cbADA закрыт; пороги пыли опущены в РЕЖИМ ВЕРИФИКАЦИИ; WETH/cbBTC оказались подписаны на фиды Aave, а не Morpho
metadata:
  type: project
---

2026-08-28 выполнен весь код-план из `liquidation_engine_base/docs/fixes/2026-08-28_PROLIV_CBADA_MISS_AND_RPC_DEGRADATION.md` §5 (там же отметки «сделано»). Разбор промаха — [[project-le-base-proliv-2026-08-28-cbada]].

🔴 **РЕЖИМ ВЕРИФИКАЦИИ (explicit-решение пользователя).** Движок за 16 суток боевого режима не сделал ни одного исполнения, поэтому задача сменилась на «взять ЛЮБУЮ ликвидацию и увидеть путь до receipt'а». `MORPHO_MIN_DEBT_USD` 200 → **10.0**, `MORPHO_MIN_PROFIT_USD` 3.0 → **0.50**, оба env-override. Гейт срабатывания (`MORPHO_HF_EXECUTION_THRESHOLD=0.9997`, ончейн-confirm) НЕ тронут — 28.08 он отработал верно.
🔔 **ВЕРНУТЬ 200/3.0 после первых успешных receipt'ов** — иначе фильтр так и останется отключённым.

🆕 **Находка сверх плана: WETH и cbBTC были подписаны на фиды AAVE, а не Morpho.** Это разные инстансы фида со своими раундами: ETH/USD Aave `0x9dA00D23` (aggr `0xD772F6D9`) vs Morpho `0x71041ddd` (aggr `0x05c84a58`); BTC/USD Aave `0x3A932b28` vs Morpho `0x64c91199`. Замер 28.08: $2431.31 age 98s против $2429.69 age 140s. То есть по двум самым крупным рынкам периметра (cbBTC/USDC $1.34B, WETH/USDC $78M) мы смотрели на соседний светофор. Переподписаны на фиды Morpho. ⚠️ **При возврате Aave в `SUPPORTED_PROTOCOLS` вернуть Aave-адреса** (они в комментарии рядом в config.py) или развести фиды по протоколам.

Добавлены в `CHAINLINK_FEEDS`: cbADA→ADA/USD `0x34cD971a…`, cbDOGE→DOGE/USD `0x8422f3d3…`, cbXRP→XRP/USD `0x9f0C1dD7…`, SOL→SOL/USD `0x975043ad…`. У KTA и USDe Chainlink-фида НЕТ (`BASE_FEED_1` ревертит `'no data'`) — preconf-форы у них не будет.

Инструменты (переиспользовать, не писать заново): `scripts/fixes_2026-08-28/resolve_perimeter_feeds.py` (blue-api → рынки → `BASE_FEED_1` → `description()`), `scripts/fixes_2026-08-28/rpc_pool_health.py` (статус каждого провайдера, ключи не печатает).

Тесты: `tests/test_proliv_2026_08_28_fixes.py` (31). Полный прогон 618 passed / 3 failed / 8 errors — падения и ошибки преддекватны (Aave-путь `test_sniper_gates::TestHappyPath`, фикстура БД `test_resurrect_scan`); базовая линия ДО правок была 5 failed / 8 errors.

Открыто: P0 газ на операторах (0.0004 ETH → нужно 0.02–0.05), продление квот GetBlock/Ankr/Thirdweb. Статус инстанса → `.claude/VIRGINIA.md`.

**Задеплоено на Virginia 2026-08-28 19:31 UTC** (коммиты `fddb61cb` + `9c8bb635`), NRestarts=0, ни одного traceback, ни одной строки `410 Gone`. Верифицировано на живых данных:
- `prices bootstrapped: **16/16** Chainlink feeds + **6/6** DEX-spot` — впервые полностью (было 5/12 и 7/16; `bootstrap_prices` стоял на одном base.org и 429-ил, теперь ротирует по списку поллера);
- `[PRICE] WETH aggregator resolved: 0x05c84a58…` и `cbBTC → 0xe5ec87a3…` — агрегаторы Morpho, а не Aave;
- `cbADA/cbDOGE/cbXRP/SOL aggregator resolved` — все четыре новых фида в WS-подписке;
- `[PRICE] dex_spot cbXRP/SOL/cbADA/cbDOGE → фолбэк` — демотация работает;
- 🎯 **`[FLASHBLOCKS] oracle_preconf cbADA price=0.2013 round=138`** — ровно тот сигнал, которого не существовало 28.08 днём и из-за отсутствия которого ушли $2 362.

Проверить позже: вотчлист после полного сида census (было 1686 при пороге $200 — с $10 должен вырасти) и первый реальный receipt.
