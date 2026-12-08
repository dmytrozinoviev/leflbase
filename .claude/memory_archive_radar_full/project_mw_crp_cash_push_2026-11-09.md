---
name: project-mw-crp-cash-push-2026-11-09
description: "Moonwell CRP+MTG3 LIVE 09.11 08:52 (53725b1d) — пополнение кэша сухого залога пушем Mint/RepayBorrow (было тиком N+4, конкурент N+2); TG «почему» по книге до ликвидации; приёмка — первая `[MW] cash push … fire≥1`"
metadata:
  node_type: memory
  type: project
  originSessionId: d46a140a-12fa-435e-8314-6c708e86dc2c
  modified: 2026-11-09T08:54:05.477Z
---

09.11 08:37 пропуск 0x2e29 cbBTC→USDC $39: под водой ~11+ ч (HF 0.997), но кэш mcbBTC 0 → флешем не закрыть. Mint 0.044 cbBTC в 55115241 → конкурент 0x5ac9 (флеш Balancer V3) в 55115243#2; наш тик CR — 55115245. TG показал HF=1.060 — это остаток после ликвидации (rest push refresh раньше on_log).

Фикс LIVE 08:52 UTC (`53725b1d`): CRP — Mint/RepayBorrow mToken в WS denim_feed → поток `mw_cash_push` (без RPC, предпроверка ×3 через 0.12 с, ≤2 выстрела); MTG3 — причина фиксируется до refresh. Откат `MOONWELL_CASH_PUSH=0`.

**Why:** «мы должны быть первыми и точными везде» (владелец); сухие рынки (USDC, cbBTC) держат 25–43 стоящих позиции.
**How to apply:** приёмка по событию — строка `[MW] cash push … fire≥1`; если только `preflight no` при пополнении — смотреть, успевает ли latest за preconf. См. [[feedback-acceptance-by-event-not-timer]], [[project-mw-cr-nr-2026-10-30]].
