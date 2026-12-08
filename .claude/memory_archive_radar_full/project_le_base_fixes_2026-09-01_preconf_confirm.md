---
name: project-le-base-fixes-2026-09-01-preconf-confirm
description: le-base F1-F6 пролива 30/31.08 реализованы и задеплоены 01.09 — confirm судит по preconf-состоянию + ratio-коррекция; ключевые замеры RPC
metadata:
  type: project
---

**2026-09-01.** Все кодовые пункты плана `docs/fixes/2026-08-31_PROLIV_CBXRP_CONFIRM_BLOCKS_PRECONF.md`
закрыты и задеплоены на Virginia (коммиты `12a3bd07`, `d3dd685c`). Подробности — §11-§13 того файла,
сводка — в [[project-virginia-le-base-instance-2026-08-12]] / VIRGINIA.md.

**Что было не так по существу:** движок платил за preconf-фору и сам же её блокировал —
confirm выносил вердикт `eth_call`-ом без block-параметра (`latest`), т.е. по состоянию ДО
той цены, ради которой фора и существует. $4 903 за одну ночь.

🔴 **Три замера с Virginia, которые определили дизайн (не переоткрывать):**
1. `mainnet-preconf.base.org` **лимитирован**: 52-61 мс когда пропускает, ~1950 мс либо прямой
   `{"code":-32016,"over rate limit"}` когда нет — **одинаково на `latest` и `pending`**, значит
   это лимит узла, а не цена тега. Насыщает его наш же `flashblocks_feed` (200 мс armed).
2. **Alchemy `pending` НЕ флешблочный** — отстаёт от `latest` (50725351 против 50725353).
   Как источник преконфа бесполезен.
3. Alchemy `latest` — p50 34 мс, авторитетен по СУММАМ, но по цене отстаёт на transmit.

**Отсюда два пути к вердикту, а не один:** (a) preconf@`pending` первым звеном цепочки со
СВОЕЙ короткой отсечкой 150 мс; (b) `preconf_ratio` — суммы с `latest` + движение ончейн-HF
по отношению preconf/sealed цены (transmit меняет ровно одно число). Только False→True,
только в `1.0 ≤ hf < 1.02`. Дальше — armed-очередь (F2).

**Приёмка после следующего пролива** — heartbeat `[MORPHO_REFRESH]`: `confirm_src=`
(preconf@pending / preconf_ratio должны быть > 0), `armed=…(fired=…)`, `insane_liq_price=`;
и `[SNIPER_FAST] phase1_armed morpho` (уже подтверждён живьём 01.09).

🔴 **Открыт единственный кодовый долг — F5: платный низколатентный RPC под confirm+broadcast**
(`MORPHO_CONFIRM_RPC_URLS` уже готов, ждёт эндпоинта). Плюс старый P0 — газ на операторах.
