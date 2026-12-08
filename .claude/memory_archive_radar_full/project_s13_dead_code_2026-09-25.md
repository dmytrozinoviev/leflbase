---
name: project-s13-dead-code-2026-09-25
description: "S13 25.09.2026 — снято 1814 строк мёртвого кода v3; OP=8 опровергнут ончейн, redeploy контракта Morpho не нужен"
metadata: 
  node_type: memory
  type: project
  originSessionId: 18142ee1-631c-4a40-8b04-8aeb3b0be3d3
  modified: 2026-09-25T05:50:41.808Z
---

Сессия S13 (R3) закрыта по коду **25.09.2026**, прод не тронут. Разбор —
`liquidation_engine_v4/docs/21_DEAD_CODE.md`. Удалено **2 302 строки**, тесты `739 passed / 0 failed`
(733 → 726 после сноса legacy-пути с его 7 тестами → 739 с +13 на детектор каскадов).

🎯 **Главное, что снимает блокер: «OP=8 dead core» опровергнут ончейн.** Комментарий
`sniper_loop.py:627` утверждал, что боевой файр Morpho на Arbitrum ждёт redeploy
контракта. Проверено запросами с бесплатного `arb1.arbitrum.io/rpc`:

* прод-адрес из серверного `.env`: `MORPHO_CONTRACT_ADDRESS = 0x807e357fB00114E6506B456D5edE89a506124813`;
* `eth_getCode` = 12 501 байт, локальная сборка `FlashLiquidatorProtocol.sol` = те же
  12 501 байт, после маскирования четырёх immutable (карта `immutableReferences` из
  `artifacts/build-info/`) — **0 расхождений побайтово**;
* immutable Morpho = `0x6c247b1F6182318877311737BaC0844bAa518F5e`, живой Morpho Blue
  (15 582 байта кода, `owner()` = `0xfd358f49…`, `DOMAIN_SEPARATOR()` отвечает).

🔴 **Вывод: redeploy контракта для боевого файра Morpho НЕ нужен** — на проде ровно
тот исходник, в котором есть ветка `OP_MORPHO_LIQ = 8`. Метод сверки (маскирование
immutable по карте из build-info) годится для любой будущей проверки «что реально
стоит на проде».

🔴 **Крупнейшая находка кода: замкнутый мёртвый остров в горячем пути**, 267 строк в
`workers/sniper_broadcast.py` — `_fire_async` и оба его sync-моста в hot loop плюс
sync-keepalive WSS. Подробности и урок метода → [[feedback-dead-code-reference-is-a-token]].

**Три развилки, решённые пользователем 25.09 (второй заход сессии):**
* 🔴 **`/cascade` соединён.** Соединять было нечего: `analysis/cascade_detector.py`, на
  который ссылается докстринг предиктора, **никогда не существовал** →
  [[feedback-phantom-module-imports]]. Модуль написан, подключён к
  `liquidation_analytics_worker` (не к горячему пути — запись в SQLite оттуда уже убивала
  воркеры), 13 тестов. Арб-колонки заполняются **нулями**: трек закрыт замерами, и
  `/cascade` больше не показывает «Оценочный арбитраж». Откат —
  `CASCADE_DETECTOR_ENABLED=false`;
* 🔴 **подграф UOE снесён целиком** — 484 строки в 5 модулях плюс `/strategies`,
  запросы `strategy_stats`, типы `RAW_OPPORTUNITY`/`RANKED_OPPORTUNITY`, флаг
  `OPPORTUNITY_QUEUE_ENABLED`. Побочно: `decision_worker` на каждой не-атакующей
  возможности собирал объект и публиковал событие с **нулём подписчиков**;
* 🔺 **семь таблиц** (шесть + `strategy_stats`) остались только в DDL — в Postgres их
  создавать не нужно, записано в `05_POSTGRES_MIGRATION.md` §4.3. DDL в SQLite не
  трогали: это схема прода.

🔺 **Деплой:** отдельного окна не требует, но после второго захода это уже не только
уборка — детектор каскадов добавляет поведение в поток `liquidation_analytics_worker`.
Прицепить к деплою S30 или S12a. Откат детектора — флаг, остального — тег.
Ветка `s3-a3-util-monitor`, коммиты `55fb46d3` (уборка) и следующий за ним (развилки).
