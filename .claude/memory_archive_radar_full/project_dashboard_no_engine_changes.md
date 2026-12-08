---
name: project-dashboard-no-engine-changes
description: "Дашборд (DASHBOARD_DESIGN.md) строится БЕЗ изменений движка — /opt/radar не трогаем, пока владелец явно не вернётся к работам по движку"
metadata: 
  node_type: memory
  type: project
  originSessionId: 9428139f-08c8-4730-bb47-3f043513e5d6
---

> ⚠️ ОБНОВЛЕНО 2026-06-13: движок «разморожен» владельцем ровно для одного патча — G1 full сделан. Все 6 экранов дашборда + полный live Экрана 1 готовы. См. [[project-g1-full-watchlist-live]]. Ниже — исходное решение 2026-06-12 (контекст этапов 1–4).

Решение владельца 2026-06-12: на повестке только дашборд, движком сейчас не занимаемся.

**Why:** владелец явно остановил предложение патчить движок (G1 snapshot watchlist) — «я сейчас не хочу заниматься движком - только дашборд на повестке». Движок LIVE на проде, любое изменение — риск.

**How to apply:** все этапы дашборда (1–4, экраны 1–6) реализуются без единого изменения в liquidation_engine_v3 / /opt/radar: БД движка читается read-only (`mode=ro`), live-цены индексер берёт из блокчейна сам (G1-lite: oracle_ratio = liq_price из DB positions × живой AnswerUpdated-стрим). Патч G1 (snapshot из движка) — отдельное будущее решение владельца. Все документы дашборда — в `/Users/tehnoezh/Documents/Radar/dashboard/docs/` (DASHBOARD_DESIGN.md перенесён туда из liquidation_engine_v3/docs 2026-06-12; план MVP-1 — MVP1_PLAN.md). Код дашборда — `dashboard/collector/` + `dashboard/frontend/`, деплой в `/opt/radar-dashboard/` (НЕ /opt/radar). Стек: FastAPI + React; live-состояние in-process (БЕЗ Redis — пересмотрено 2026-06-12: продюсер и потребитель один процесс, внешняя шина не нужна; Redis/Valkey войдёт только при G1 full); история — SQLite dashboard.db; хостинг Ohio отдельным systemd-сервисом с nice +10. Транспорт будущего сплита движка не предрешён — выбирать по boundary_stats.
