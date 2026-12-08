---
name: project-mw-internal-error-2026-10-20
description: le-base 20.10 MW tick error ×1433 = -32603 Internal error от Infura без ротации; MW-IE 1cf9a0b2 LIVE 05:16 UTC
metadata:
  type: project
---
Ночь 20.10 (и 19.10 01–02 UTC): MW-тики падали на `-32603 Internal error` — `_is_transport_error` не считал это сбоем узла, `_call` не ротировал. Виновник — **Infura** (назван пулом сразу после фикса). MW-IE `1cf9a0b2` LIVE 20.10 05:16:52 UTC: -32603/-32001/block not found/header not found → ротация + кулдаун; бэкап `backups/pre_MW_IE_20261020_051620/`.

MW-IE2 `224b2081` LIVE 06:38 UTC: Infura вынесена из головы пула (ниже Tenderly; 11×-32603 за 77 мин и днём, tick p50 460 мс vs Tenderly 109 мс).

**Why:** любой неизвестный пулу код ошибки = тик целиком мимо при round-robin по 4 узлам.
**How to apply:** Infura в голову protocol pool не возвращать без пробы; следить за 429 dRPC-key (24 за 5 мин после MW-IE2). См. [[feedback-transient-rpc-error-must-not-be-a-verdict]].
