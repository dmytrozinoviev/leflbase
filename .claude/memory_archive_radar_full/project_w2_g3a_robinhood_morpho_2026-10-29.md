---
name: project-w2-g3a-robinhood-morpho-2026-10-29
description: "W2 G3a ✅ закрыт 29.10 — Robinhood Chain = Arbitrum без Timeboost (0.104 с); Morpho ❌ (G3a-2), атомарный арб ≈ $2.1k/сут чистыми, гонка спама ❌ (S8); дальше G3b"
metadata:
  node_type: memory
  type: project
  originSessionId: ca3c40de-e980-4461-a7c8-2412ed0122ec
  modified: 2026-10-29T09:53:55.793Z
---

G3a (29.10, коммит 50bbc43f, отчёт `new_directions/r2_windows/w2_growth/reports/g03a_2026-10-29_robinhood_chain.md`):
Robinhood Chain 4663 — Nitro/ArbOS 61, блок 0.104 с, FIFO, Timeboost нет (нет `timeboosted` в квитанциях), фид
`wss://feed.mainnet.chain.robinhood.com` в формате arb1. Morpho `0x9D53…1010`: $475M займов, 99% стейбл↔стейбл (LLTV 0.915);
ликвидации ≈ $93k бонуса за 4 мес. (89% — каскад wsNET W37–W40), после него ≈ $420/сут; 105 ликвидаторов, Atlas нет.
USDe/USDG: оракул-константа → «ликвидация процентом» в момент, известный заранее; одна частичная ликвидация на пересечение
(24.10 $250k → ≈ $6.5k, tx #1 в блоке); размер ограничен пулом USDe/USDG v4 на $1M.

G3a-2 (69673996, Hetzner `w2_g3a2b_20261029_1012`): реплей 854k событий — 2 пересечения LLTV за историю, ликвидация через
0.6 с после расчётного момента, 29/32 позиций ≥ $100k владельцы ведут сами, ≥ 3 оператора стреляют каждый блок заранее.
Morpho Robinhood ≈ $420/сут комками — разве что расширение le-base, решение владельца.

**Why:** первый кандидат W2 в нашей специальности (стек le-base Morpho + порядок Arbitrum, как таймерный выстрел SVR cutoff).
S8 за 28.10 (Hetzner `w2_g3a_rh_20261029_0931`, g03a §5): тело $7.9k валово / $2.1k чисто в сутки (как Base), tip 0,
газ ревёртов $4.5k/сут, 24 контракта > $10/сут; заголовок «$14.7k» = 2 хвостовые tx ×33, одна — агрегатор `0x24b271d7…`
(добавлен в NOT_SEARCHER s8_daily). Ключи S7 (CEX-DEX HyperEVM) шлют ≈ 28k одност. свопов/сут в `0xc33acc93…` → тейкер для G3b.

**How to apply:** G3a закрыт целиком; дальше по W2 — G3b (prop AMM Base, тейкеры). G3a-3 (задержка Ohio→секвенсор RH) —
только если владелец решит расширять le-base/lec на Robinhood. Связано: [[project-w2-growth-propamm-robinhood-2026-10-29]], [[project-lec-robinhood-deferred-2026-10-29]], [[feedback-delta-arb-catches-lp-managers]].
