# LEFLBASE — ликвидационный движок Base (le-base)

Отдельный проект, выделен из `Radar/` 08.12.2026, чтобы не смешивать контекст с арбитражным движком
(`Radar/arb_engine_base`). Здесь работаем **только** над ликвидациями на Base.

## Что это

`liquidation_engine_base/` — бот-ликвидатор на **Base**: Morpho Blue + Moonwell (+ Aave), форк v3 (Arbitrum),
Postgres. Флеш-займ → погашение долга → залог → своп → прибыль; почти весь рынок Base забирает Atlas / Chainlink SVR,
движок играет **вне Atlas** (остатки после metacall, гонки transmit, платный разлок Moonwell).

**Состояние на 08.12.2026: ⛔ ВЫКЛЮЧЕН с 29.11.2026 15:28 UTC** (решение владельца — CPU отдали арб-движку).
Сервер `le-base-44` удалён 30.11; полный архив прода (БД, боевой `.env`, дерево, юниты, кроны) —
`liquidation_engine_base/server_archive_le-base-44_2026-11-30/`. Как поднять снова — память
`reference_le_base_archive_2026-11-30.md`.

Последняя боевая схема (20–21.11): два пути Morpho — VT2G (KEY_5) и остатки за Atlas (LEFT KEY_3 + V6/VTS2 KEY_4);
Moonwell — только MVT (KEY_2); солвер Atlas выключен 20.11. Упор — баланс полос, капитала извне нет.

## Что читать в начале сессии

1. `.claude/VIRGINIA.md` — паспорт сервера и журнал выкладок (шапка 29.11 и «Обновлён»); файл большой, читать шапку
   и нужные разделы (`## Сервер`, `## Деплой`, `## Текущий статус движка`).
2. `.claude/MORPHO_PATHS.md` — пути Morpho, раздел «ТЕКУЩАЯ СХЕМА 20.11.2026».
3. `.claude/MOONWELL_PATHS.md` — 8 путей Moonwell, шапка 21.11 (MPO).
4. По задаче: `.claude/RPC_MAP.md` (RPC), `.claude/ATLAS.md` и `.claude/ATLAS_SOLVER_STRATEGY.md` (Atlas/солвер),
   `.claude/MW_GOV_LANE.md` (governance-полоса Moonwell), `.claude/MORPHO_STANDING_R1_PLAN.md`.
5. Память проекта (`MEMORY.md` грузится сама) — тематические указатели `index_*.md`.

## Карта папок

| путь | что |
|---|---|
| `liquidation_engine_base/` | код движка: `main.py`, `config.py`, `core/`, `workers/`, `services/`, `cache/`, `db/` (Python-пакет + схема), `tg/`, `tests/` (pytest, `-m "not network"`), `scripts/` (пробы, реплеи, операции, солвер Atlas), `contracts/` (Hardhat + Foundry: Morpho V5/V6/V7/Lite, Moonwell V1–V6/Lite, AtlasSolver V1–V3) |
| `liquidation_engine_base/docs/` | пайплайн, модель газа и гонки, ревизия RPC, `fixes/` — разборы проливов по датам, `2026-10_MOONWELL/`, `le-base/` — precheck рынка (авг), `liquidation_engine_base_v2/docs/2026-10_BASE_PROGRAM/` — программа BR |
| `liquidation_engine_base/server_archive_le-base-44_2026-11-30/` | архив прода (🔴 секреты, не в git) |
| `.claude/` | паспорта и сводки (см. выше); `OHIO.md`, `ARBITRUM_PATHS.md` — история v3; `memory_archive_radar_full/` — полная копия памяти Radar на 08.12 (все 524 файла, включая арбитражные — справка, в контекст не тянуть) |
| `liquidator_market_analysis/` | исследования рынка ликвидаций (Base, скан 24 сетей, вне Atlas); без `arbitrum/` (645 МБ, остался в Radar) |
| `scripts/mw_gov_lane.sh` | включение/выключение governance-полосы Moonwell на проде |
| `new_directions/r2_windows/w1_denim/` | переход le-base на Denim: отчёты `reports/s01…s11`, код проб (без сырых `data/`, 600 МБ — в Radar); `new_directions/mw_batch_q/` |
| `hetzner_archive_2026-11-30_le_base/` | прогоны проб le-base с Hetzner (Moonwell, Atlas-реплеи, VT2G, SVR) — выборка, не в git |
| `archive/` | `docs/` — документы v4 (аудит v3↔le-base, ревизии RPC, бэкпорт Morpho); `liquidation_engine_v3/docs/` (план Morpho Phase C, Atlas); `strategy_expansion/base/`; `market_map_2026-08/`; `git_history/` — журнал 784 коммитов le-base |
| `arb_engine_base/docs/sessions/D29_2026-11-29.md` | подробности выключения le-base 29.11 (единственный файл из арб-проекта) |
| `liquidation_engine_core/` | малое ядро **lec** (отдельный движок, не форк le-base): Gnosis Aave V3, бэкран transmit Chainlink; сервис `lec-gnosis` 🟢 на Hetzner `pylnist` (`/opt/lec`); `docs/` — план S0–S8, Robinhood (отложено), лёгкий Arbitrum (исследование), план Moonwell Lite; venv не перенесён |
| `new_directions/r2_windows/w2_growth/` | отчёты G2/G3a — Robinhood Chain и Morpho (источник для lec × Robinhood) |
| `ПУТЕВОДИТЕЛЬ_ПО_РЫНКУ_ЛИКВИДАЦИЙ.md` | вводная по рынку для новичка |

Пути в документах и памяти вида `liquidation_engine_base/...`, `.claude/...`, `liquidator_market_analysis/...`
считаются от корня проекта. Упоминания `liquidation_engine_v3/`, `liquidation_engine_v4/`, `arb_engine_base/`,
`new_directions/`, `noedge/` — это `Radar/` (v3/v4 — в `Radar/archive/`).

## Правила

- Язык общения — русский; время в отчётах владельцу — как в исходных документах (UTC, в TG — Турция UTC+3).
- **Секреты:** `.env*`, `*.pem`, `server_archive_*/` содержат приватные ключи KEY_*, токен TG, ключи RPC — не коммитить,
  не отправлять наружу. Локальный `liquidation_engine_base/.env` — старый (27.09); боевой — в `opt_le-base.tgz` архива.
- **Сводки держать актуальными:** при любой выкладке, смене `.env` или статуса пути — в той же сессии обновить
  `VIRGINIA.md` → `MORPHO_PATHS.md` → `MOONWELL_PATHS.md`.
- **Деплой** — только полной командой из `VIRGINIA.md § Деплой` (сухой прогон, читать каждую строку: `--delete` сносил
  серверные `backups/` и `data/`); в пролив — никаких стопов и рестартов.
- **Деньги на цепи:** перед любой tx назвать что, с какого кошелька, сколько стоит; owner `0x567E…` — EIP-7702
  (ETH на него с gas 21000 откатывается). Кошельки извне не пополняются без решения владельца.
- **RPC:** горячий путь — ключи, холодные — бесключевые первыми; Ankr и платный Alchemy в пробах не использовать;
  разовую ошибку узла не считать вердиктом.
- **Пробы и стенды** — на сервере (nohup + раннер, итог в TG и в документ), не с Mac.
- Приёмка флага — по событию (выстрелы в пролив), не по таймеру.
- Не урезать включённые владельцем рынки и не добавлять автоматику без просьбы — посчитать и спросить.
- `venv/` скопирован из Radar: скрипты в `venv/bin` ссылаются на старый путь (`Radar/liquidation_engine_base/venv`),
  для работы в новом месте — пересоздать по `requirements.lock.txt` (Python 3.11 локально, 3.12 на сервере).
- Git: история кода движка до 08.12 — в репозитории `Radar` (ветка `master`, GitHub `dmytrozinoviev/lefl`, каталог
  `liquidation_engine_base/`). Здесь репозиторий свой (с 08.12.2026):
  GitHub `dmytrozinoviev/leflbase`, ветка `main`, remote `origin` по SSH. Перед коммитом новых документов и проб —
  проверять на URL RPC с ключами и токен TG; файлы с ними в git не кладём (лежат неотслеживаемыми).
