---
name: project-le-base-ra-round-alias-2026-10-18
description: "le-base 18.10 19:39 cbXRP ($21k): поток угадал раунд +1 → разлок промахнулся, мёртвые nonce ушли в t_send и держали cbDOGE; RA 13629bd0 LIVE 20:00"
metadata:
  node_type: memory
  type: project
  originSessionId: c2830447-43d5-4bba-ad70-920a629336ab
  modified: 2026-10-18T20:01:51.163Z
---

18.10 19:39 cbXRP, приз ≈$21k: все цели Atlas ликвидировал в своей tx разлока (блок 52781521); наши 10 tx ушли в 52781525 (MorphoSkipped, лог «REVERT cause=competitor»).
Причины: поток флешблоков угадывает round = последний+1 (flashblocks_feed.py `_doorbell_transmit`) → 1866 vs 1865 из лога, два shot'а; `on_unlock` искал по точному ключу; cbDOGE подписал nonce над мёртвыми 40–42 → откат невозможен → ушли в t_send (+4 с), живой cbDOGE стоял за ними.
Фикс RA (13629bd0, LIVE 18.10 20:00 UTC, бэкап /opt/le-base/backups/pre_RA_20261018): псевдоним по ev_blk, сосед ±1, gap fill сразу, `_atlas_took` перед таймером.
Открыто: между раундами SVR нет резерва полос (новый раунд подписывает над ждущими); Infura 402 Payment Required в пуле; деньги Atlas-фидов этим не достаются — см. [[project-le-base-proliv-2132-2026-10-17]].
**Why:** деплой rsync сносил data/probes/ (FBLAT) — добавлять `--filter='P data/probes/'`.
**How to apply:** при разборе «ревертов» le-base сначала сверять блок взятия Atlas и порядок nonce полосы.

DISC (46c8794a, LIVE 18.10 ~20:30 UTC): morpho_discovery стоял 05:54→20:30 — окно 2000 > потолка Tenderly 1000, -32602 не ротировался; окно 1000, -32602 → ротация, печать сбоя курсора. Дыра в missed_liquidations 18.10 06:00–19:30 не восполнена.
Цифры для решения (18.10): le-base executions с августа — 0 взятий из 95 tx. Не-Atlas после 13.10: $12.8k, из них $11.4k — окно deadlock 15.10 02:10–05:21, прочее $1.5k за 5 дней. Пролив 18.10 19:33–20:00: Atlas $27.8k, не-Atlas $75.
