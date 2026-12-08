# Moonwell в пролив 29.10 21:41 → 30.10 05:00 UTC — разбор и фиксы CR + NR

**Источники:** `logs/engine_2026-10-29.log` le-base-44 (окно по полному штампу, 51.5k строк, 1 359 строк Moonwell);
архив Base (Tenderly) — `getAccountLiquidity`/`getCash`/`getUnderlyingPrice` по блокам; реплей книги одного счёта
(`MoonwellBook.load_markets/tick/refresh` на архивном блоке → `moonwell_worker._candidates`/`_standing_value`).
Общий разбор пролива — `docs/fixes/2026-10-30_NIGHT_PROLIV_ANALYSIS.md`.

## 1. Итог

- **37 выстрелов:** 22 наших взятия (всё пыль, оценка в сумме ≈ $1), 8 проигрышей (газ ≈ $2.9, из них VIRTUAL $1.35),
  7 без квитанции — повторы тех же заёмщиков, позже взятые нами.
- **Чужие ликвидации Moonwell ≈ $815 премии.** Раунды Dual/OCR2 шли без потерь (`late=0 dropped=0`), heartbeat каждые 5 мин.
- UNLOCK_OFF и `protocol_burst` касались только Morpho — Moonwell стрелял всю ночь.

| время | позиция | премия | взял | почему не мы |
|---|---|---|---|---|
| 00:18:55 | `0x1a7c950a` VIRTUAL→USDC, долг $37k | **$745** | обёртка `0xb77ef536`, 53265095 #2 | ставка: мы #7 тот же блок, tip 0.90 gwei при расчётной гонке 54.4 gwei (≈0.13 ETH на tx; полоса `0x3F41` ≈0.004) |
| 01:31:29 | `0x9eec3976` wrsETH→USDC, repay $442 | $30 | `0x65c6da8e` | `no_route` — пулов wrsETH в таблице v5 нет (**NR**) |
| 01:31:35 | `0x33a7ec10` USDC→EURC/LBTC/tBTC, 5 ликв. за 4 бл. | ≈ $29 | `0x5ac9bc14`, `0x122905f5`, `0x605560b8` | кэш USDC появился после перехода под воду (**CR**) |
| 23:53, 02:01 | AERO/USDC, WELL→EURC | $3, $4 | платные разлоки | проигрыш 3–5 мест; WELL — `no_route` |
| прочее | WELL ×5, VIRTUAL ×2, cbBTC | ≤ $1 | — | `no_route` (WELL) или пыль |

VIRTUAL — не скорость: раунд OCR2 `0xf9036c27` пойман, платный выстрел ушёл в секвенсор (ack 43 мс) и сел в тот же блок
N*−4, что победитель. Решает капитал полос (Р3 общего разбора), фиксом кода не закрывается.

## 2. CR — кэш рынка залога появился, а позиция уже под водой

`0x33a7ec10`: залог USDC $668 + cbETH $4 169 (кэш cbETH 0), долг EURC $1 580 / tBTC $1 433 / LBTC $979.

| блок | что | книга (реплей) |
|---|---|---|
| 53267269 | HF 1.0015 | — |
| **53267270** | ETH/USD transmit `0x05c84a58` — composite-рынки (cbETH/wstETH/weETH/wrsETH) −1% сразу; WETH за Dual ждёт N*=53267275 | shortfall $27.1, **кэш USDC 0** → единственная пара EURC/wstETH = пыль $0 → кулдаун |
| **53267271** | чужой Mint в mUSDC (tx `0x2557a139…`, idx 299): кэш $442 | пара EURC/USDC repay $414, gross **$27.75** — но это не переход 0→shortfall, SF ждёт 30 с |
| 53267272 | `0x5ac9bc14` #1337 взял USDC→EURC $394 (премия $26) | — |

29.10 20:47 — тот же класс: кэш USDC 0 до 53258747, $178 в 53258748, ликвидация $1 004 (премия $67) **в том же блоке**
53258748 #1381. Moonwell USDC — util ≈ 100%, кэш мигает 0 ↔ десятки–сотни $ на чужих Mint/Repay; конкуренты берут
именно этот момент. Пометка TG «в книге, HF=0.99x — не кандидат» в обоих случаях.

**Фикс CR** (`workers/moonwell_worker._reactive`, флаг `MOONWELL_CASH_REFILL=1`): на каждом проходе — рынки, у которых
кэш был «сухим» (`moonwell_tg._cash_dry`, порог `MOONWELL_NO_CASH_USD`) и стал выкупаемым; стоящие под водой позиции с
залогом в таком рынке → `standing` в этом же тике, мимо `STANDING_RETRY_SEC`. Дальше — обычный путь стоящей позиции:
пыль по плану (`MOONWELL_STANDING_MIN_USD`), предпроверка контракта, выстрел `reactive`. Первый проход после рестарта
не считается появлением (нет прошлого состояния). Лог `[MW] cash refill USDC block=… standing=N` — только при N > 0.
Цель выстрела — голова+1: в случае 01:31 (взяли в +1 бл.) досягаемо, в случае 20:47 (тот же блок, бэкран Mint во
флешблоке) — нет; бэкран Mint по потоку флешблоков — следующий шаг, если CR покажет взятия.

## 3. NR — нет маршрута WELL и wrsETH

8 пропусков `no_route` за ночь. Таблица v5 брала пулы с резервом ≥ $5k на каждой стороне:
- **WELL** — CL-пулы тонкие (основная ликвидность — Aerodrome v2 WELL/WETH ≈ 205 WETH, v5 его не свопает):
  Uni WELL/WETH 1% `0x722BcF6c…` — 0.19 WETH ≈ $430 на стороне выхода; SlipStream WELL/WETH `0x3Ba9ce0f…` (fee 9000) — ≈ $210.
  Ночные WELL-ликвидации — repay $0–31.
- **wrsETH** — Uni wrsETH/WETH 0.3% `0x16e25fAc…` — 0.75 WETH ≈ $1.66k / wrsETH $3.45k.

**Фикс NR** (`core/adapters/v5_pools.V5_POOLS_MOONWELL_THIN`, флаг `MOONWELL_V5_POOLS_THIN=1`; `WELL` в
`config.V5_EXTRA_TOKENS`): 3 пула. Роутер на живом состоянии (`v5_pool_state.refresh_once`, 30.10 перед деплоем): WELL $33 → USDC
$32.06 (2 ноги по 2 хопа), wrsETH $475 → USDC $471.4 (1 нога) — при погашении ≈ $440 премия ≈ $30 проходит. Пул
wrsETH/WETH видит и Morpho (wrsETH — символ периметра): маршрут, которого не было; объём режет роутер по живому L.

## 4. Деплой и приёмка

Код `64c56bfe` (config.py, workers/moonwell_worker.py, core/adapters/v5_pools.py + тест), тесты 1667 ✅. Прод до = HEAD~1
(sha 3/3), бэкап `backups/pre_CRNR_20261030_085120/`, rsync 4 файла, sha 4/4, `import main` ✅ (113 пулов = 110 + 3),
рестарт 08:51:47; в 08:52:30–36 le-base перезапущен ещё раз сессией LB2 (переводы полос, код тот же). После: `[V5_POOLS]
fresh=113/113`, `[MW] started markets=21 state=2165`, Traceback 0, NRestarts 0.

**Приёмка — по событию:** `[MW] cash refill USDC … standing≥1` → `[MW_SHOT] … reactive` по позиции с залогом USDC →
`SUCCESS`/`RACE_LOSS`; для NR — `[MW_SHOT]` по WELL/wrsETH без `no_route` (план и `est`), исход в verify.
**Откат:** `MOONWELL_CASH_REFILL=0` и/или `MOONWELL_V5_POOLS_THIN=0` в `.env` + рестарт; файлами —
`cp -r backups/pre_CRNR_20261030_085120/* . && sudo systemctl restart le-base`.
