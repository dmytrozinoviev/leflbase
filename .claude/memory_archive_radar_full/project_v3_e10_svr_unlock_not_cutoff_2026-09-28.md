---
name: project-v3-e10-svr-unlock-not-cutoff-2026-09-28
description: "v3 E10 28.09 (c696e419) — OEV-бот 0x8888 входит по разлоку SecondaryRoundIdUpdated через 2–3 с после раунда, не по cutoff; флаг ARB_SVR_CUTOFF_SHOT; стейблы Aave Arbitrum тоже SVR"
metadata:
  node_type: memory
  type: project
  originSessionId: c95216b9-8323-48b1-8f0a-8a1ace0f2529
  modified: 2026-09-28T20:24:47.339Z
---

E10 ревью v3 Arbitrum закрыта кодом 28.09 (`c696e419`, док `1c0820ba`), прод ⬜ — едет в общем деплое, флаг `ARB_SVR_CUTOFF_SHOT=true`.

- Вход OEV-бота (крах 04–06.06, $10.5k) — **досрочный разлок** `SecondaryRoundIdUpdated` (196/201; tx передатчиков DON `0x8ad1…`/`0x4317ca01`, не Atlas) через 2 с (161) / 3 с (34) после `AnswerUpdated`. Чистый cutoff — 2 события, оба в блоке с возрастом раунда = cutoff+1 (условие строгое).
- Выстрел по времени уже был (scheduler 12.06, окно 27.07) — сегмент бота пришёлся на крах ДО него. Дыры: pre-warm через ~28 с, окна для LST не было, apply_ts на 1 с рано, wake на разлоке ждал getAssetPrice.
- LST-прогноз = applied_LST × раунд / applied_WETH — 120/120 точно на цепи.
- Покрытие SVR: 17 из 20 резервов, 10 агрегаторов; **стейблы USDC/USDT (CutoffTimeSet 19.08), DAI, FRAX, LUSD — тоже Dual**, tBTC = агрегатор WBTC; scheduler их не слушает (как триггер — 1/201, не делалось).
- Для E8.2: разлок sim на `latest` подтверждает; blockOverrides нужен только чистому cutoff.
- Скрипт `scripts/e10_svr_cutoff_audit.py` (`--lst-check`); `rpc()` не должен ретраить revert — иначе 20 с на пустой вызов.

**Why:** карточка E10 исходила из «cutoff без tx» (E2b искал в K только AnswerUpdated) — посылка неверна.
**How to apply:** в окне деплоя смотреть stats `e10_*` и 0 `not_liquidatable` у `svr_apply_window` ≥7 сут; см. [[project-v3-arbitrum-full-review-2026-09-28]], [[project-v3-e2b-market-replay-2026-09-28]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [v3 E10 28.09 (c696e419): OEV-бот входит по РАЗЛОКУ SVR через 2–3 с, не по cutoff; окно LST (120/120), pre-warm на раунде, apply_ts+1; флаг ARB_SVR_CUTOFF_SHOT; стейблы Aave Arb тоже SVR](project_v3_e10_svr_unlock_not_cutoff_2026-09-28.md)
