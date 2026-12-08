---
name: reference-hetzner-archive-2026-11-30
description: "Локальная копия наших данных с Hetzner pylnist (~/research, /opt/lec, .env/ключи) от 30.11 и что на сервере наше/чужое"
metadata:
  node_type: memory
  type: reference
  originSessionId: f03580cb-7ec8-400e-ade2-4836bfe45e4c
  modified: 2026-11-30T08:10:10.068Z
---

**Архив:** `/Users/tehnoezh/Documents/Radar/hetzner_archive_2026-11-30/` (2.0 ГБ, gitignored `/hetzner_archive_*/` в корневом `.gitignore`; ⚠ секреты: `.tg`, `.tg_engine`, `k1/p1_key2.hex`, `ms/.env.*_probe`, `arb/thegraph.key`, `opt/lec/.env` = ключ оператора lec). `README.txt` + `SHA256SUMS`.
- `research.tgz` — ~/research без venv/__pycache__/.git, 6426 файлов = серверу (runs/, data/, ms/, nd/, av/, k1/, arb_engine_base/…)
- `lec_and_home.tgz` — /opt/lec без venv (.env, book, journal), ~/backups (lec.env.*), ~/p1_*.sh, ~/mwn, ~/probes, старый юнит
- `crontab_ubuntu.txt`

**Сервер — общий:** наше только `~/research`, `/opt/lec` + `lec-gnosis.service`, кроны `w1_s8` (до 05.12), `k1_family`, `market_watch`. Остальное (pylnist, vip-crm, email-builder, crm-extractor, fifa, cogenta, stalwart, pm2, postgres 18, nginx) — ЧУЖОЕ, не трогать. 30.11 погашены 3 мёртвых цикла ожидания с 12/17.10; запущенных проб не было. Ничего на сервере не удалялось.
Связано: [[reference-hetzner-pylnist]], [[project-lec-rl-fix-2026-11-30]].
