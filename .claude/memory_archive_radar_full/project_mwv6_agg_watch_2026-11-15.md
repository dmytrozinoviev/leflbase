---
name: project-mwv6-agg-watch-2026-11-15
description: "15.11 MWV6 0xFB5149a7 LIVE 10:31 (один рынок на сухом рынке — держим mTokens) + GNET солвера LIVE; агрегаторы в спокойном рынке +0.1…+0.25% стоимости cbBTC, наблюдатель agg_watch 72 ч на Hetzner до 18.11 15:41 (перезапуск после утечки fd) — разобрать первым делом"
metadata:
  node_type: memory
  type: project
  originSessionId: 4b53da1a-baf4-4959-bc13-944bf001d1ba
  modified: 2026-11-15T15:34:34.805Z
---

- **MWV6** `0xFB5149a74da8A344B3013ac2b00FD01A0755B815` (owner nonce 271, операторы 272–275), код `15bbfa9c`, LIVE 15.11 10:31 UTC вместе с GNET (`a8e51e7a`), бэкап `backups/pre_MWV6_GNET_20261115_103100/`. `.env`: адрес V6 + `MOONWELL_CONTRACT_V6=1` (V4/V5=1). Остаток mTokens копится в контракте → периодически owner `withdraw(mUSDC,0)` и redeem при кэше. Приёмка — `MoonwellKept` в нашей квитанции. Откат — адрес V5 0x3222…1174 без флага V6.
- **Агрегаторы (§18 стратегии):** Kyber/Velora публичны; Bebop cbBTC не котирует; 1inch/0x — ключ. Спокойно: +0.1…+0.25% стоимости (≈+5% премии = разрыв обычных раундов). Ограничения: газ (Kyber 9–16M, Velora-MM 3.7–5.9M при лимите 6M на всё), API 0.7–2 с ≈ всё окно, calldata живёт ~3–10 с.
- 🔬 `agg_watch` на Hetzner: `~/research/runs/agg_watch_72h_20261115_1037/` (ticks.jsonl, report.txt, TG). Критерий «делать контракт с ногой агрегатора»: в пролив ≥ +0.2% стоимости и исполнение на +3 с ≥ 80%.

⚠️ 15.11 15:30: agg_watch сломан утечкой сокетов (1024 fd) — данные только 10:37–14:44 UTC (1 пролив: 10 cbBTC +0.20% 7/7 — на границе, 30 cbBTC −0.25%). ✅ Фикс сокетов + перезапуск 15.11 15:41 UTC → `~/research/runs/agg_watch_72h_20261115_1541/`, до 18.11 15:41 (стратегия §19.2). Живой atlas-solver не течёт (10 сокетов).

**Why:** владелец 15.11 просил V6 + проверить агрегаторы/RFQ, прежде чем строить. См. [[project-review-corrections-2026-11-15]].
**How to apply:** после 18.11 15:41 — `agg_watch.py summary` по новому и старому (10:37–14:44) ticks.jsonl (режим pour!) → решение по §18.
