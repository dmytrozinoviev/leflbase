---
name: project-base-denim-2026-11-05
description: "🔴 Base Denim mainnet 05.11.2026 18:00 UTC — le-base ГОТОВ в тени (01.11): Morpho и Moonwell через denim_feed (3 WS-полосы DS), переход автомат по цепи; 05.11 после 18:00 — чек-лист s04c §6 п.8–12"
metadata:
  node_type: memory
  type: project
  originSessionId: b7bb137a-8d0e-4ca4-bcb1-18069d8fc9fd
  modified: 2026-11-01T15:23:49.887Z
---

Base Denim: 200-мс канонические блоки вместо флешблоков. Sepolia — 21.10.2026 18:00 UTC. **Mainnet — 05.11.2026 18:00:00 UTC** (релиз `base/base` v1.5.1). Миграция: `newFlashblocks` → `newHeads`, `pendingLogs` → `logs`; данные канонические, `pending` = последний блок.

**Статус 01.11 — всё на проде le-base в тени, руками в 18:00 ничего не переключаем:**
- С4a–С4e выложены 31.10 (последний код `bf040ba5`); С4d — переход включает **цепь** (шаг соседних заголовков < 2 с), не метка; перенос хардфорка → остаёмся на флешблоках + TG.
- E1OFF `.env` 01.11 03:36 — сдвиги после Denim: SVR −0.30, Moonwell −0.30, gov −0.28 (по Sepolia E1: окно блока [T−0.435; T−0.235]).
- DS 01.11 15:15 (`236c3d3f` + `DENIM_WS_LANES=hl=publicnode,h=Infura|Infura_2,l=Chainstack_2`) — параллельные WS-полосы, дедуп; в тени heads 30/мин, err 0.
- Покрыты оба протокола: Morpho 1/2/4/5/V6 и Moonwell OCR2/Dual/платные/governance — канонические логи в те же обработчики `flashblocks_feed` (таблица s04c §4). Пути 1/2 (разлок/transmit) после Denim — лучшее N+1, не тот же блок.
- Откат: `DENIM_MODE=old` + restart; DS — убрать строку `DENIM_WS_LANES`.

**Не проверено до mainnet:** сам переход, сдвиги (E1 mainnet 06.11 — [[project-e1-mainnet-after-denim]]), логи по новым полосам, хвост задержки заголовка (Sepolia 1% до 0.8 с), квоты Infura/Chainstack #2 под подписками.

Сторож `~/probes/bin/denim_watch.py` (cron */2 → TG) + поток `denim_status` в движке (TG за 60/5 мин, +5/+60 мин, «поток молчит», `/denim`). Напоминание cron 03.11 09:00 UTC.

**DN 04.11 19:56 (`7d86ed00`, LIVE):** ревью перехода — ETA governance MW по base_time (было 2·Δn), окна в блоках ×10 после Denim (`base_time.scale_blocks`), дефолты сдвигов −0.30/−0.30/−0.28; путь 1 после Denim: хвост — гонка RT/BL ≤15 gwei (`SVR_DENIM_TAIL_RACE`), без разлока → N\* (`SVR_NO_UNLOCK_NSTAR=1`) — TODO «путь 1 без разлока» этим закрыт; `DENIM_WS_LANES` = publicnode hl + drpc hl(→tenderly) + tenderly l (тень 36 ч: 111 переподключений publicnode). 05.11 смотреть: `[SVR_SHOT] nstar no_unlock`, tip хвоста, `lanes` в `[DENIM] 60s`. N+1 — [[project-base-own-node-n-plus-1]].

**✅ 05.11 ПЕРЕХОД СОСТОЯЛСЯ:** первый блок Denim 53556127 (18:00:00), движок переключился сам в 18:00:01; первые ~20 мин хвост заголовка p90 до 2 с, с 18:20 p50≈90/p90≈100–150 мс, err 0. Первый разлок Atlas (JitoSOL 5718) — наша гонка V6 в **N+2** (подтверждено на mainnet). publicnode `logs` терял ≈87% событий → **MW+PRECONF 19:00:33** (`b78a7ff1`): полоса логов `l=mainnet-preconf.base.org|tenderly` (p50 −11 мс к timestampMs против tenderly 240), V6 ждёт хвост логов tx Atlas ≤60 мс. Детали — VIRGINIA «MW+PRECONF».

**Why:** владелец 27.10 — будильник и максимально быстрое оповещение о переходе.
**How to apply:** 05.11 после 18:00 — сессия: чек-лист `new_directions/r2_windows/w1_denim/reports/s04c_…` §6 п.8–12, калибровка сдвигов по первым `landed`/`verify`. Сводно — `.claude/MORPHO_PATHS.md` § Denim, [[project-r2-windows-2026-10-28]], [[reference-base-sepolia-providers-denim]].
