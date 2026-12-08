---
name: project-dashboard-borrowers
description: "Dashboard Borrowers screen — data model, the HF-semantics bug, and the 2026-06-14 redesign"
metadata: 
  node_type: memory
  type: project
  originSessionId: 9247c043-dfe8-416e-9d6a-82aa50136204
---

Дашборд `/Users/tehnoezh/Documents/Radar/dashboard` экран **Borrowers**. Переработан 2026-06-14.

**3 БД:** `DASH_DB_PATH` (пишем мы), `ENGINE_DB_PATH` (движок, RO, ISO-timestamps; execution_attempts — epoch), `WATCHLIST_LIVE_DB_PATH` (`/opt/radar/db/watchlist_live.db`, пишет движок каждые 2s через `services/watchlist_snapshot_publisher.py`). Engine-БД на сервере — локально отсутствуют, тест только degraded-путей.

**Корневой баг (почему карточки ≠ таблица):** на экране ТРИ разных HF, их раньше молча смешивали:
- `live_hf` = снапшот `hf` = `price/liq_price` (CEX-прокси, двигается каждые 2s) — **это считают KPI-карточки**;
- `onchain_hf` = последний getUserAccountData (свежий лишь для HOT);
- `bd_hf` = `positions.health_factor` в БД — **заморожен на момент breakdown**.
Старая таблица фильтровала/показывала `bd_hf`, а карточки — `live_hf` → не совпадали. Плюс «HOT» означал 3 вещи: карточка (hf<1.02), чип-тир и фильтр (оба = `presigned_fresh AND hf<1.02` из эвристики паблишера). `stale_hot` зависел от presign-тира → маскировался при потере presign.

**Что сделано (queries.py + app.py + Borrowers.tsx):**
- `_hf_tier()` чисто по HF (HOT<1.02, MAINT<1.10, OBS<1.30), `_eff_hf()` = onchain→live→bd. Тиры и таблица теперь одной семантики с карточками.
- `borrowers_list` переписан: снапшот-первичный, дедуп по заёмщику, стабильная сортировка (tiebreak borrower — таблица не «скачет»), фильтр HF по live_hf, новые фильтры armed/liquidatable/offwl, колонки live/on/bd HF раздельно.
- `borrowers_overview`: новые метрики `at_risk` (ликвидируем + не готов), `liq_unarmed/liq_stale/liq_blocked/liq_oc_stale`; `stale_hot` теперь по HF<1.10 (не по presign-тиру).
- Фронт: риск-полоса KPI, actionable-таблица «ликвидируемы и не готовы», панель свежести оракула/цены (reuse `oracleGaps`), **инфра-панель root-cause** (reuse `sysMetrics`: cpu_steal/load1/engine_cpu — high steal→attack_refresh timeout→stale liq_price→Gate 9), тиры по HF. presign — отдельное измерение (колонка ⚡), не часть тира.

**Задеплоено 2026-06-14** через `dashboard/deploy/deploy.sh` (rsync на Ohio `/opt/radar-dashboard/`, excludes .env/data/*.db*; `systemctl restart radar-dashboard`). Проверено live (g1-full): `tiers.HOT == funnel.hot` (баг устранён), все новые поля/эндпоинты отдаются. Веб: https://lefl.duckdns.org (nginx basic-auth).

Цель экрана: видеть «кого можем пропустить прямо сейчас» — протухание цены (oracle age/gap), stale liq_price (Gate 9 >120s), onchain-слепота, не-вооружённость. См. [[feedback-core-principle]].
