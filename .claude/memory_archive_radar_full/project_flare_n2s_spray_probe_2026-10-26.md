---
name: project-flare-n2s-spray-probe-2026-10-26
description: "Flare N2s спрей-проба запущена 26.10 14:44 UTC на Hetzner: replay 99 событий R1 + live 24 ч (финиш ≈27.10 15:05); стоимость спрея решает порог по долгу"
metadata:
  type: project
---

N2s — `market_scan_2026-10/scripts/ms_n2s_flare_spray.py` (5c1dd721), план и итог — УЗЛЫ_2026-10-26.md §6a «N2s».
Прогоны на `ssh pylnist`: `~/research/runs/n2s_replay_20261026_1451`, `~/research/runs/n2s_live2_20261026_1511` (TG раннера).
Разбор досрочно: `python ms_n2s_flare_spray.py report --out <live>/data --replay <replay>/replay.json`.
Дым: блок Flare ≈1 с, FTSO-шаг p50 1.2 bp / p99 8.5 bp, RTT до валидаторов из hel1 медиана ≈38 мс; FLR на Binance нет — Bybit WS.
Пыльная позиция у порога даёт 78k выстрелов/сут ≈ $6.4k/мес → спрей только по долгу ≥ $X.

**Why:** проверка, стоит ли брать cpx12 fsn1 (€11.49) под боевой спрей Flare без узла ([[reference-avalanche-flare-gossip-validators-only]]).
**How to apply:** вердикт = replay-доля премии при пороге m × live-стоимость при том же m и долге → вписать в §6a/§7, затем шаг 2 или закрыть.
