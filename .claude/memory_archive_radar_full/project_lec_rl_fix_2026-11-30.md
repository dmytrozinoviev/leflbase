---
name: project-lec-rl-fix-2026-11-30
description: "lec-gnosis 30.11 — петля рестартов 429 (755 за 7 сут) починена: 8 бесплатных RPC без ключей, общий карантин 429, spread фоновых пулов, RestartSec 60"
metadata:
  node_type: memory
  type: project
  originSessionId: f03580cb-7ec8-400e-ade2-4836bfe45e4c
  modified: 2026-11-30T08:10:04.121Z
---

**Симптом (26–30.11):** TG «сторож: книга стоит → выход», рестарты 7 → 14 → 76 → 114 → 303 → 241/сут. Код не менялся с 21.11.
**Причина:** все бесплатные RPC Gnosis отдавали 429; `core/rpc.py Pool` шёл строго по порядку toml → первый узел получал ВСЮ нагрузку (до 7 пулов на одном URL: книга, detect, ref, head, live, pending), после 429 возвращался через 5 с; падение книги → systemd через 5 с → старт книги пачкой → 429 (петля). Плюс -32602 «beyond current head» и лимит «10 addresses» считались NEG → BookError/падение.

**Фикс RL, выложен 30.11 07:52 и 08:02 UTC (`deploy/deploy.sh --go --install`, тесты 100/100):**
- `core/rpc.py`: общий карантин URL на 30 с при 429/«rate limit» (`_RATE_UNTIL`, `rate_limited()`), `Pool(spread=True)` — круговой порядок; «beyond current head», «addresses per request/is allowed» → FAIL (узел)
- spread: книга (read/logs), live (аудит/фиды), head; горячие detect/ref/shot/send — порядок toml
- pending: узел на карантине не опрашивается; `pending_poll_s` 0.4 → 1.0 при 4 узлах (снимок каждые 0.25 с)
- `networks/gnosis/network.toml`: +rpc-gbc.gnosischain.com, +rpc.ap-southeast-1.gateway.fm/v4/gnosis/non-archival/mainnet, +gnosis.api.pocket.network, +gnosis.oat.farm (проба с IP Hetzner; список отказников — в комментарии toml). **Только бесплатные без ключей — требование владельца.**
- юнит `RestartSec` 5 → 60
**Итог:** 10 мин после — 0×429, 0 BookError, 0 сторож, 0 рестартов; transmit увидели → список 4 мс.
✅ Коммит `d809b5ba` в **master** (30.11, через временный индекс, без переключения ветки; не запушен). На ветке arb-engine-base эти файлы висят как изменённые (содержимое = master) — НЕ коммитить их в ветку arb, уйдут при слиянии master. drpc в smoke sendRaw иногда ReadTimeout (free plan) — не поломка.

**How to apply:** если 429 вернутся — смотреть `journalctl -u lec-gnosis | grep -c 429`, `stats.rate_skip` в pending; новые узлы — только пробой с Hetzner (pending +1 блок / getLogs по blockHash с >10 адресами / sendRaw 0x00). Связано: [[project-lec-core-gnosis-2026-10-15]], [[reference-hetzner-pylnist]].
