---
name: project-v3-review-round6-2026-10-01
description: "v3 ревью раунд 6 (после деплоя K) — сессии L0–L8; L2 (K2 в один проход) код 9c56766d, L4 (классы RPC, замер ёмкости) код 669a2bdb — не выкачены"
metadata:
  node_type: memory
  type: project
  originSessionId: 81615e20-4331-4ba1-9185-89d23af3e05a
  modified: 2026-10-01T13:02:26.050Z
---

Документ: `liquidation_engine_v4/docs/2026-10-01_V3_ARBITRUM_REVIEW_ROUND6.md` (сессии L0–L8, §4).

- L0 (ключ owner v20 в git) и L6 (контракт v21 / флеш Morpho) — владелец 01.10 отложил: репозиторий закрытый, к контракту вернёмся позже.
- L2 ✅ 01.10 код `9c56766d` (не выкачен): флаг `ARB_K2_SAME_PASS` (дефолт off) + `ARB_K2_INLINE_BUDGET_MS=60`. При enforce — sim-first причина `k2_band`; без enforce — inline свежий getUserAccountData. Нужен только enforce (J5 шаг 1 / L1), НЕ `SIM_FIRST_D`. Тесты 1455 passed, 2 skipped.
- L4 ✅ 01.10 код `669a2bdb` (не выкачен): `services/rpc_priority.py`, флаги `ARB_RPC_PRIORITY_CLASSES` / `ARB_RPC_SHED_ON_CASCADE` (off), строка `[RPC_CLASS] 60s`. Замер: publicnode ~5 батч/с (~7 req/s), pokt <5/с, tenderly ~3–5/с; dRPC публичный 40/с, но с Ohio 58% на голове и p50 134 мс — НЕ ставить в свежие. Фон прода на publicnode 3.6 req/s = половина ёмкости. fresh_reader/sim идут мимо web3 → в `[RPC_PROFILE]` их не видно. Платный узел — только если `[RPC_CLASS] unknown/fire_req > 5%` (L3). Тесты 1468 passed.
- L9 (добавлена 01.10, §3.9/§4.11, ⏳): TG «🩺 ws_lead stuck: ARB lead=27638ms» 12:45 UTC — ЛОЖНАЯ тревога сторожа FIX-1.5 (`oracle_tx_worker._ws_lead_watchdog`): lead = calldata − ПРОШЛОЕ подтверждение (~30 с), окно <1 с на раунд; период сторожа 30 с совпал с ~30-с раундами ARB → 5 снимков в фазе. Гейт 16 не сработал ни разу. Фикс: залип = `t_chain` не двигался; re-confirm не ставит `t_chain` над свежим pending (иначе ~1 с открыт гейт 16/borderline). Флаг `ARB_WSL_WATCHDOG_V2`, окно 3.
- L3 ✅ 01.10 (коммит `33928ed9`, без деплоя): прод-подобный стенд — движок в colima VM 1 vCPU (квота 0.75 по бенчу S24) + `rpc_proxy.py` (лимиты L4). Каскад CAS200 (WETH+WBTC −2%×8, 253 цели, 93 годных): ноутбук / 1 vCPU / 1 vCPU+L4 — ВСЕ 87/93, p50 1.7 с, $35.8k. CPU 10% ядра (p95 21%) → `c8g.large` НЕ нужен. 429 у выстрелов 63%, «не знаю» 12.8% (L4 on: 35% / 8.9%), но на деньги 0 → платный RPC НЕ нужен; L4 флаги включать в окне 3. Одни и те же 6 промахов на любом железе (≈$3k): стейбл-залог со вторичным WETH/WBTC (HF_BATCH видит <1, снайпер не просыпается) + weETH/DAI `oracle_above_liq_confirmed` → новая сессия L10 (§4.12). V05U/E30 на стенде L3 не прогнаны (стенд остановлен по просьбе владельца — грузит Mac). Стенд: anvil виснет на Tenderly → `archive_relay.py` обязателен; мерить секундами, «≤3 блока» на форке шумит.
- Деплой L2 и L4 — окно 3 (§4.10) вместе с L4/L5/L7/L9, после стенда L3. K6 всё ещё только в рабочем дереве (коммит — в L1).

- L12 ✅ 02.10 (§4.14, код `42d23026`+peer IP, не выкачен): доставка фида. С Ohio IP Cloudflare 104.20.39.96 первая в 98.3%, 172.66.171.45 отстаёт p50 5.3/p90 27 мс (разлоки p50 16 мс); 3→4 соединения ~1 мс — не добавлять; arb1-feed = тот же релей; arb1-sequencer 404. Флаг `ARB_FEED_CONN_RACE` (off) → окно 2a; L12b `ARB_FEED_PREFER_IP` (закрепить FEED-A за быстрой IP) — по 24 ч `[FEED_RACE]`, окно 3. Лимит релея → [[reference-arb-feed-relay-connect-limit]].

**Why:** весь разрыв кода K до потолка реплея ($2.1–3.1k за 4 мес.) — лишний проход полосы K2.
**How to apply:** следующие шаги — L1 вечером ≥19:36 UTC, L10 (промахи решения из L3), окно 3 с L4 on; см. [[project-v3-review-round5-2026-10-01]].

**L12b (02.10, код 36189417, не выкачен):** `ARB_FEED_PREFER_IP` (пусто = off) — только FEED-A на wss://<IP>/feed с SNI/Host исходного хоста; B/AIO — DNS. Мёртвая IP: TCP-проба 3 с, 3 неудачи → 10 мин DNS. Код едет в окне 2a с пустым флагом; окно 3 — строка .env по 24 ч `[FEED_RACE]`. Приёмка: first A ≥ 90%, unlock_feed_late < 10%.

**L7+L8+L9 (02.10, код 3c8da8f0 + 3b4874a9, док e5fd99be, флаги off):** L9 `ARB_WSL_WATCHDOG_V2` — залипание = 120 с без подтверждений, re-confirm не ставит t_chain над свежим pending, алерт с числом блокировок гейта 16; L7 `ARB_LOG_QUIET`, wl_evict без PENDING (→ wl_pending_clear); L8 `ARB_QUOTE_GAS_FIT` — доли котировки, чей газ свопа (QuoterV2 gasEstimate) > лимит×0.9−600k, отбрасываются (корень swap_oog weETH 0xb8eD), gas_would_drop в обоих состояниях; `no_presign` в [REFRESH] HOT. 0x2642 = пыль $3.72 (раунд 5 §3.5 ошибся в 1000×). Код — окно 2a, флаги + удаление 6 мёртвых флагов .env — окно 3. 1595 passed.


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🔴 [v3 ревью раунд 6 01–02.10: L1/L11/L5 на проде; код L2/L4/L10/L12/L12b/L7/L8/L9 ждёт окон 2a (код, флаги off) и 3 (флаги); L0/L6 — владелец](project_v3_review_round6_2026-10-01.md)
