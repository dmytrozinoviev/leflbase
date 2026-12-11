# Архив

Всё, что описывает прошлое состояние и **не является текущей работой**. Ничего не удалено, только перенесено;
история в git сохранена (`git log --follow`). Текущая работа — [`../le2/`](../le2/).

## Уборка 08.12.2026: переход на le2

В корне остались только `le2/` (новый движок), `archive/`, `.claude/` (паспорта и настройки), `CLAUDE.md`.
Всё остальное перенесено сюда **с сохранением внутренней структуры**. Правило чтения старых ссылок в документах и
памяти: путь `X/...` из списка ниже теперь лежит в `archive/X/...`.

| что | было | что это |
|---|---|---|
| `liquidation_engine_base/` | корень | **le-base v1** — код, контракты, тесты, скрипты, `docs/` (разборы проливов). ⛔ выкл с 29.11. Внутри неотслеживаемые 🔴 секреты: `.env`, `le-base-key.pem`, `server_archive_le-base-44_2026-11-30/` (полный архив прода) |
| `liquidation_engine_core/` | корень | малое ядро **lec** (Gnosis Aave V3). 🟢 **LIVE на Hetzner `pylnist` (`/opt/lec`)**; здесь — снимок на 11.12 и скелет для le2. Рабочая копия с 11.12 — проект `/Users/tehnoezh/Documents/LECGNOSIS`, здесь не править |
| `liquidator_market_analysis/` | корень | исследования рынка ликвидаций (Base, 24 сети, вне Atlas) |
| `new_directions/` | корень | переход на Denim (`r2_windows/w1_denim/`), Robinhood/Morpho (`w2_growth/`), `mw_batch_q/` |
| `scripts/` | корень | `mw_gov_lane.sh` — governance-полоса Moonwell на проде v1 |
| `arb_engine_base/` | корень | один файл: подробности выключения le-base 29.11 |
| `hetzner_archive_2026-11-30_le_base/` | корень | прогоны проб le-base с Hetzner (не в git) |
| `ПУТЕВОДИТЕЛЬ_ПО_РЫНКУ_ЛИКВИДАЦИЙ.md` | корень | вводная по рынку для новичка |

## Унаследовано из Radar (лежало в архиве до 08.12)

| что | что это |
|---|---|
| `docs/` | документы v4: аудит v3↔le-base, ревизии RPC, бэкпорт Morpho |
| `liquidation_engine_v3/docs/` | план Morpho Phase C, Atlas, инциденты v3 |
| `strategy_expansion/base/` | сканеры протоколов Base (июнь) |
| `market_map_2026-08/` | срез TVL лендингов на 03.08 |
| `git_history/` | журнал 784 коммитов le-base из репозитория Radar |
| `STRATEGY_EXPANSION_RESEARCH_2026-06-12.md`, `V3-РЕСУРСЫ-И-СЕРВЕР.md`, `ПЕРЕЕЗД-С-AWS.md` | заметки периода v3 |

Ссылки внутри этих файлов на `liquidation_engine_v3/`, `liquidation_engine_v4/` и `README.md` ведут в репозиторий `Radar/`.
