---
name: project-le-base-fixes-2026-09-03-proliv-cbxrp
description: "le-base 03.09 — фиксы G1-G7 по проливу 02.09 ЗАДЕПЛОЕНЫ на Virginia; 429 в RPC-пуле оказались чужими (confirm-цепочка гейтов), дефолтный executor asyncio был 6 потоков"
metadata: 
  node_type: memory
  type: project
  originSessionId: 61eccc75-0edd-460d-9d4d-6dc2d3af3225
  modified: 2026-09-03T17:50:12.139Z
---

Фиксы G1–G7 по разбору пролива 2026-09-02 — коммиты `384e2302` (G1–G6) и `e6268605`
(G7), план и статус в `liquidation_engine_base/docs/fixes/2026-09-03_FIXPLAN_PROLIV_CBXRP.md`.
✅ **Задеплоено на Virginia 2026-09-03 ~20:24 UTC**, NRestarts=0, `[DB] migration 1 applied`.

Тесты: 712 passed / 2 failed (базовая линия `TestHappyPath`, см.
[[reference-v3-local-venv]]). Новый файл `tests/test_proliv_2026_09_02_fixes.py`, 36 тестов.

## Три неочевидных корня, найденных в коде (не в самом разборе)

**1. Дефолтный executor asyncio был узким местом пути (G2).** `asyncio.to_thread`
исполняется в ДЕФОЛТНОМ executor'е loop'а = `min(32, cpu+4)` = **6 потоков** на 2 vCPU
Virginia, при `MORPHO_PARALLEL_CANDIDATES=8`, и его же делят все to_thread в
`sniper_gates`. Каскад кандидатов сериализовался по 6 слотов × (150 мс preconf +
250 мс Alchemy) — это и есть регресс 0.5 → 2.6 с. Теперь свой пул на 16 под confirm +
дефолтный executor hot-loop на 32.

**2. Preconf-фолбэк существовал всё время (G1).** Замер curl 2026-09-03: растущий
pending-вид и рабочий `eth_getLogs{fromBlock:"pending"}` отдают **три** бесплатных узла —
`mainnet-preconf.base.org`, `mainnet.base.org`, `base-rpc.publicnode.com`.
`base.drpc.org` и `1rpc.io/base` отстают на сотни блоков (мёртвые реплики), в список
не входят. Проверено живьём: смерть головного узла стоит 294 мс и одного переключения.

**3. «429 в RPC-пуле» (находка №8) были ЧУЖИЕ — баг атрибуции (G7).**
`on_protocol_429(exc)` штрафовал `_providers[_idx]` («кто активен»), а не «кто ошибся».
Confirm-цепочки ОБОИХ гейтов (`morpho_gate:213`, `compound_gate:87`) строят фетчеры на
СВОИХ Web3 (preconf/Alchemy), а `confirm_liquidatable` / `is_liquidatable_now` на ошибке
зовут ту же функцию. Каждый таймаут preconf-узла остужал невиновного провайдера пула.
Воспроизведено: 21 отказ ОДНОГО чужого эндпоинта → 19/19 в кулдауне с `total_requests=0`
→ `get_protocol_w3()` спит **30 с внутри admission-скана**. Это объясняет и «все 19
провайдеров за секунду» (§3.4), и вклад в `adm_lag=3067s` / `cycle≈49m` (находка №9).
Замер на сервере: старый процесс — **244 ротации за 30 мин = 488/час** (разбор говорил
«~470»), после фикса счётчик `rot` в heartbeat.
🔴 Затухание серии отказов сделано **по окну**, а не через `mark_ok`: `mark_protocol_ok()`
в этом пуле не вызывает НИКТО, счётчик рос бы монотонно.

## 🔴 Побочный эффект G5, который надо помнить

Мягкий кап tip'а (`GAS_TIP_SOFT_CAP_GWEI=0.05`) делает резерв одной tx фиксированным
(≈0.000091 ETH), поэтому кошелёк с 0.0004 ETH теперь подписывает **любой** приз;
`max_signable_profit_usd` возвращает `inf`, в `[OPERATORS]` печатается `≤$∞`.
Пункт P0 «пополнить операторов» от 21.08 этим НЕ закрыт (0.0004 ETH ≈ 4 файра по газу),
но перестал быть блокером на каждой дорогой сделке.
Кап — гипотеза на трёх ончейн-точках одного блока; поднимается одной env, если
окажется, что позиция всё же покупается ставкой.

## Новые поля heartbeat `[MORPHO_REFRESH]` (приёмка фиксов)

`preconf_ep=` ok/err по каждому источнику preconf · `cb=` срабатывания circuit-breaker'а
confirm'а · `fee_clamp=` сколько ставок урезано под баланс (>0 = кошельки тонкие) ·
`pool=cooled/rot/foreign/unattr/allcooled/off[...]` — 🔴 `foreign>0` означает, что кто-то
ДО СИХ ПОР сообщает пулу о чужих ошибках · `by_size=` в `adm_queue` — слоты приоритета.

## 04.09 — отказ от платного Alchemy + два дефекта ротации

У Alchemy **исчерпана месячная квота** (429 на все три роли) →
[[feedback-alchemy-quota-exhausted-free-rpc-faster]]. Цепочка confirm и receipt-путь
переведены на бесплатные (Chainstack 10 ms p50 против 0/12 у платного).
Плюс `services/ws_endpoint_pool` (общий кулдаун WSS: Alchemy-шторм) и ротация
`ORACLE_AIO get_logs` на ЛЮБОЙ отказ (было только на 429 → dRPC 408 сутками, 230
ошибок за 30 мин → 0). Подробности в `.claude/VIRGINIA.md`.

🔴 SSH к Virginia открыт по allowlist `/32`, IP провайдера ротируется в
`188.125.171.0/24`. Таймаут SSH ≠ падение сервера: сверять по CloudWatch
(`CPUUtilization` ~10% + полный `CPUCreditBalance` = инстанс жив).

## Открыто

* бэкфилл `is_atlas`/`solver` по истории `missed_liquidations` не делался;
* та же схема атрибуции по `_idx` осталась в `rpc_cold_pool` и `rpc_logs_pool` — там нет
  чужих репортёров, только межпоточная гонка внутри пула;
* независимые от этой работы дефекты, видные в логе Virginia: `[MORPHO_WS]` не
  подключается к Alchemy WSS (Retries exceeded), `[ORACLE_AIO] get_logs 408` на
  `base.drpc.org` в цикле.

Связано: [[project-le-base-proliv-2026-09-02-atlas-98-percent]],
[[project-atlas-on-base-confirmed]], [[project-le-base-fixes-2026-09-01-preconf-confirm]].
