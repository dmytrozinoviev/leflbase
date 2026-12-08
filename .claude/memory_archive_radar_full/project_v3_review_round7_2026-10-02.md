---
name: project-v3-review-round7-2026-10-02
description: "v3 ревью раунд 7 (02–03.10) — окно 2b выкачено 03.10 12:06 (487e4b40, код N2/N3/N1-2/N5/N5b/N8, флаги off); N4-2: Nodies-ключ STALE_STATE → вне вердиктов; дальше .env шаг 2"
metadata:
  node_type: memory
  type: project
  originSessionId: 52c2f4d1-46a8-4e83-87ed-31f7aa45ca84
  modified: 2026-10-02T20:01:48.680Z
---

Документ: `liquidation_engine_v4/docs/2026-10-02_V3_ARBITRUM_REVIEW_ROUND7.md`.

- **N6 (окно 3a) ✅ 02.10 19:50:52 UTC**, только `.env` (бэкап `backups/2026-10-02_W3a/`), код `03d55f3d`: `ARB_FEED_PREFER_IP=104.20.39.96`, `ARB_RPC_BROADCAST_2`=Nodies-ключ (`lb.nodies.app`, ключ только в серверном `.env`, не в git/доках), `ARB_L10_STUCK_INDEX/ARB_LOG_QUIET/ARB_WSL_WATCHDOG_V2=true`, удалены 6 мёртвых флагов. +10 мин чисто; журнал −45%; фид A/AIO на 104, B на 172 — сейчас 172 первым 97–98% (утром 104) → разнообразие IP работает.
- Nodies-ключ владелец уже давал — не просить повторно; он в `/opt/radar/.env` (`ARB_RPC_BROADCAST_2`).
- **N2 код ✅ `f0c24417` (03.10), флаг `ARB_VERDICT_CONFIRM_NEG` off, на прод НЕ выкачен**: отказ sim/fresh_reader только подтверждённый вторым свежим узлом, `revert_unconfirmed` = «не знаю», `[VERDICT] 60s`. Стенд N2A/N2B не прошёл: anvil получает SIGKILL через ~5.5 мин даже без движка (вероятно, давление памяти ноутбука, своп 3.4/5 ГБ) — перед стендом перезагрузить/освободить память.
- **03.10:** N4-2 замер ✅ (7 разлоков): Nodies-ключ `lb.nodies.app` — 1 `STALE_STATE` (номер U, цена до разлока) → **в вердикты НЕ ставить**, только бродкаст [2]; Chainstack/publicnode — 0. Код (флаги off, прод не тронут): N8 `b5895c76` `ARB_WEB3_NO_RETRY`, N1-2 `d3c80320` `ARB_FEED_IP_DIVERSITY`, N5 `a49c6895` `ARB_SIM_BLOCK_ALERT_MIN_PROFIT`, N3 `62efc012` `ARB_RPC_VERDICT_URLS`/`ARB_RPC_SVR_FRESH_URLS`, N5b `d95da7d3` `ARB_CORR_ETH_CLOSED`. Корень фантома 0x6e94 — формула J9 у «замкнутой» ETH-позиции = шум/шум (цены движка vs Aave). Цена Aave LST на Arbitrum = WETH × getRatio адаптера (сверено ~1e-12) → HF замкнутых позиций от цены ETH не зависит; N5b: invariant + seed-путь по LST-залогам + пересев по смене ratio. S2b (RI) — владелец пропустил 03.10. **Окно 2b выкачено 03.10 12:06 UTC** — код `487e4b40`, тег `prod-2026-10-03-W2b`, `.env` не менялся, +10 мин чисто. Тень: `[CORR_CLOSED]` ≈300 замкнутых из ≈490 разборов/мин (много e-mode-петель) → перед `ARB_CORR_ETH_CLOSED` посчитать позиции у края (seed-потолок 15/цикл). Дальше — `.env` шаг 2 (§4.9): MIN_PROFIT=10, FEED_IP_DIVERSITY, VERDICT_URLS без tenderly; CONFIRM_NEG/WEB3_NO_RETRY — после стенда.
- Дальше (было): **N2** (вердикт «не стрелять» только при подтверждении вторым узлом, флаг `ARB_VERDICT_CONFIRM_NEG`), N4 шаг 2 (проба K4 состояния Nodies), N3, N1 шаг 2, N5, **N8** (повторы web3 5× вне SVR — горячий путь `sniper_oracle`, добавлено 02.10; хвост M4b, нигде не был запланирован).

**Why:** продолжение раундов 5–6 и [[project-paid-rpc-storm-mode-2026-10-01]].
**How to apply:** «следующая сессия» = первая ⬜ в §0.2/§4 документа; запись на прод — не из auto mode ([[feedback-auto-mode-blocks-prod-writes]]).


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🔴 [v3 ревью раунд 7 02–03.10: N6 окно 3a на проде; окно 2b ✅ 03.10 12:06 (487e4b40, флаги off) → .env после тени; N4-2: Nodies-ключ STALE_STATE → вне вердиктов; N5b — замкнутые ETH-позиции invariant](project_v3_review_round7_2026-10-02.md)
