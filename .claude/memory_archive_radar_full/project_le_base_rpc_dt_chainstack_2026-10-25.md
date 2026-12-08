---
name: project-le-base-rpc-dt-chainstack-2026-10-25
description: "le-base 25.10 12:42: dRPC-key (бесплатный план) выгорает за ~5 мин под нашей нагрузкой → DT a537ce11 в хвост пулов; Chainstack вернули новым ключом (карантин с 05.10 снят)"
metadata:
  type: project
---

25.10.2026 шторм 429 в протокольном пуле le-base (09:10–12:00+, oracle_logs 0/5, Moonwell pass 0.4→1.3 с). Корень — dRPC-key в голове round-robin: «You reached free plan rate limit» (code 15). Новый ключ base 15/15 на пробе → через ~5 мин нашей нагрузки 429 на всё. Значит, бесплатный dRPC под нагрузку голов пулов не годится, сколько ключей ни меняй (лимит, вероятно, на аккаунт).
DT a537ce11 LIVE 12:42: dRPC-key в хвост protocol/cold/attack/oracle_logs. Chainstack (Base) новым ключом, `RPC_QUARANTINE_HOSTS` = только getblock. После: protocol 5–6/9, oracle_logs 6/6, pass p50 407 мс.
**Why:** владелец спрашивал «держал же раньше» — раньше нагрузку делил Chainstack; с 05.10 (карантин) его долю взял dRPC-key.
**How to apply:** Chainstack free ≈3M/мес — прошлый ключ выгорел за ~6 нед.; при 403 Chainstack снова в карантин через `RPC_QUARANTINE_HOSTS`. Ohio: арбитрум-ключи, которые дал владелец 25.10, — ровно те, что уже стоят в /opt/radar/.env (Chainstack 4/4 строки, dRPC 2/2, сверено полностью); 5/5 живы — менять нечего. Ключи Base и Ohio разные (dRPC base ≠ arbitrum). Откат DT — `backups/pre_DT_20261025_124140/`. Связано: [[project-paid-rpc-hot-path-2026-10-04]].
