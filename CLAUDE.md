# LEFLBASE — ликвидационный движок Base

Отдельный проект, выделен из `Radar/` 08.12.2026, чтобы не смешивать контекст с арбитражным движком
(`Radar/arb_engine_base`). Здесь работаем **только** над ликвидациями на Base.

## Что сейчас

**le2** (`le2/`) — вторая версия движка, пишется с нуля с 08.12.2026. Статус: 🔄 фазы 1 (ядро без стратегий) и 2
(фиды, книги Morpho/Moonwell, пулы DEX, аудитор раундов) — код готов; с 15.12 идёт сессия 1 плана
`le2/docs/2026-12-15_POUR_0306_REVIEW_AND_SESSIONS.md` на сервере `le2-base` (32.197.24.84, `ssh le2`), 162 теста, фаза 1 и сессия 1 приняты (16.12), сессия 2 закрыта (`le2/docs/2026-12-16_POUR_0306_CHECKS.md`), M1 ждёт G18 (газ) и ставку b0, Moonwell выкл флагом до сессии 11, тень идёт без ключевых RPC (владелец: вернуться к RPC в конце работ); фаза 0 закрыта (капитал ≈$4000, отдельный AWS,
S1+S2, журнал+снимок, Python 3.12 asyncio — `le2/docs/2026-12-08_PHASE0_DECISIONS.md`).
Основание — полное ревью v1 `le2/docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md`: что доказано деньгами,
архитектура v2, стратегии S1/S2, процесс по фазам и вопросы к владельцу (§5).

**le-base v1** (`archive/liquidation_engine_base/`) — бот-ликвидатор Morpho Blue + Moonwell, форк v3. ⛔ **ВЫКЛЮЧЕН с
29.11.2026 15:28 UTC** (CPU отдали арб-движку), сервер `le-base-44` удалён 30.11. Полный архив прода (БД, боевой
`.env`, дерево, юниты, кроны) — `archive/liquidation_engine_base/server_archive_le-base-44_2026-11-30/`.
Как поднять снова — память `reference_le_base_archive_2026-11-30.md`. Последняя боевая схема (20–21.11): Morpho — LEFT
(KEY_3) + V6/VTS2 (KEY_4) + VT2G (KEY_5); Moonwell — только MVT (KEY_2). Итог по деньгам за жизнь: ≈$2–2.5k брутто.

## Что читать в начале сессии

1. `le2/README.md`, план `le2/docs/2026-12-08_NEXT_STEPS.md` (статусы фаз) и итог ревью
   `le2/docs/2026-12-08_REVIEW_LE_BASE_V1_AND_V2_DIRECTION.md`; срезы ревью — `le2/docs/review_v1/01–05`.
2. По задаче — паспорта v1 в `.claude/` (это справка о v1 и о сети Base):
   `VIRGINIA.md` (сервер и журнал выкладок; 380 КБ, читать шапку и нужные разделы), `MORPHO_PATHS.md` («ТЕКУЩАЯ
   СХЕМА 20.11.2026»), `MOONWELL_PATHS.md` (шапка 21.11 MPO), `RPC_MAP.md`, `ATLAS.md`, `ATLAS_SOLVER_STRATEGY.md`,
   `MW_GOV_LANE.md`, `MORPHO_STANDING_R1_PLAN.md`.
3. Память проекта (`MEMORY.md` грузится сама) — тематические указатели `index_*.md`.

## Карта папок

| путь | что |
|---|---|
| `le2/` | **новый движок v2**: `docs/` — итог ревью, план `NEXT_STEPS`, `review_v1/` (деньги, пути, исполнение, архитектура, уроки) |
| `archive/` | всё прошлое (уборка 08.12), карта — `archive/README.md` |
| `archive/liquidation_engine_base/` | le-base v1: `main.py`, `config.py`, `core/`, `workers/`, `services/`, `cache/`, `db/`, `tg/`, `tests/`, `scripts/`, `contracts/` (Morpho V5/V6/V7/Lite, Moonwell V1–V6/Lite, AtlasSolver V1–V3), `docs/` (пайплайн, газ и гонки, RPC, `fixes/` — разборы проливов), 🔴 `server_archive_le-base-44_2026-11-30/` |
| `archive/liquidation_engine_core/` | малое ядро **lec** (Gnosis Aave V3) — снимок на 11.12, скелет для le2. 🟢 LIVE на Hetzner `pylnist` (`/opt/lec`); **рабочая копия с 11.12 — отдельный проект `/Users/tehnoezh/Documents/LECGNOSIS`**, здесь не править |
| `archive/liquidator_market_analysis/` | исследования рынка ликвидаций (Base, 24 сети, вне Atlas) |
| `archive/new_directions/` | переход на Denim (`r2_windows/w1_denim/reports/`), Robinhood (`w2_growth/`), `mw_batch_q/` |
| `archive/hetzner_archive_2026-11-30_le_base/` | прогоны проб le-base с Hetzner (не в git) |
| `archive/scripts/mw_gov_lane.sh`, `archive/arb_engine_base/…/D29_2026-11-29.md`, `archive/ПУТЕВОДИТЕЛЬ_ПО_РЫНКУ_ЛИКВИДАЦИЙ.md` | служебное v1, выключение 29.11, вводная по рынку |
| `archive/docs/`, `archive/liquidation_engine_v3/`, `archive/strategy_expansion/`, `archive/market_map_2026-08/`, `archive/git_history/` | унаследовано из Radar |
| `.claude/` | паспорта v1 (см. выше), `OHIO.md`/`ARBITRUM_PATHS.md` — история v3, `memory_archive_radar_full/` — копия памяти Radar на 08.12 (справка, в контекст не тянуть) |

**Старые пути.** В документах, памяти и паспортах пути вида `liquidation_engine_base/...`, `liquidation_engine_core/...`,
`liquidator_market_analysis/...`, `new_directions/...`, `scripts/...`, `hetzner_archive_*/...` написаны до уборки 08.12:
читать как `archive/<тот же путь>`. `.claude/...` не переезжал. Упоминания `liquidation_engine_v3/`,
`liquidation_engine_v4/`, `arb_engine_base/` (кроме файла D29), `noedge/` — это `Radar/`.

## Правила

- **Ревью после правок** (агент `reviewer`, `.claude/agents/reviewer.md`) — только когда есть что ловить: правка кода
  le2 или v1, конфига (`network.toml`, `pools.json`, флаги `.env`), контрактов, скриптов выкладки, всего, что шлёт tx
  или трогает деньги. Запускать до доклада «готово», коммита и выкладки; передать задачу и объём. Найденное — исправить
  или прямо назвать владельцу. **Не нужен** для документов, памяти, формулировок, переносов файлов без смены кода.
  Если владелец сам просит ревью — запускать всегда.
- Язык общения — русский; время в отчётах владельцу — как в исходных документах (UTC, в TG — Турция UTC+3).
- **Секреты:** `.env*`, `*.pem`, `server_archive_*/`, `hetzner_archive_*/` содержат приватные ключи KEY_*, токен TG,
  ключи RPC — не коммитить, не отправлять наружу. Локальный `archive/liquidation_engine_base/.env` — старый (27.09);
  боевой — в `opt_le-base.tgz` архива прода.
- **le2:** целевой размер — 6–9k строк, ≤100 параметров; у флага — дата удаления; стратегия ≤500 строк и только
  поставляет план, исполняет общее ядро; выключенный путь удаляется из кода. Код v1 не копировать модулями —
  переносить точечно (список в `le2/README.md`).
- **Сводки держать актуальными:** при любой выкладке, смене `.env` или статуса пути — в той же сессии обновить
  документы le2 (а для v1, если его поднимут, — `VIRGINIA.md` → `MORPHO_PATHS.md` → `MOONWELL_PATHS.md`).
- **Деплой** — только сухой прогон первым, читать каждую строку (`rsync --delete` сносил серверные `backups/` и
  `data/`); в пролив — никаких стопов и рестартов.
- **Деньги на цепи:** перед любой tx назвать что, с какого кошелька, сколько стоит; owner `0x567E…` — EIP-7702
  (ETH на него с gas 21000 откатывается). Кошельки извне не пополняются без решения владельца.
- **RPC:** горячий путь — ключи, холодные — бесключевые первыми; Ankr и платный Alchemy в пробах не использовать;
  разовую ошибку узла не считать вердиктом.
- **Пробы и стенды** — на сервере (nohup + раннер, итог в TG и в документ), не с Mac.
- Приёмка флага — по событию (выстрелы в пролив), не по таймеру.
- Не урезать включённые владельцем рынки и не добавлять автоматику без просьбы — посчитать и спросить.
- `archive/liquidation_engine_base/venv/` скопирован из Radar и не работает (пути на старое место); для запуска v1 —
  пересоздать по `requirements.lock.txt` (Python 3.11 локально, 3.12 на сервере).
- Git: репозиторий `dmytrozinoviev/leflbase`, ветка `main`, remote `origin` по SSH (с 08.12.2026). История кода v1
  до 08.12 — в репозитории `Radar` (`dmytrozinoviev/lefl`, `master`). Перед коммитом новых документов и проб —
  проверять на URL RPC с ключами и токен TG; файлы с ними в git не кладём.
