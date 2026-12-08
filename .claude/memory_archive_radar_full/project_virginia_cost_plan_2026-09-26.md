---
name: project-virginia-cost-plan-2026-09-26
description: Virginia le-base 26.09 — уходим с EC2+платного egress, остаёмся в us-east-1/Ashburn; 🔴 LIVE на Lightsail le-base с 27.09 07:05:56 UTC, EC2 Virginia удалён; приёмка V8 до 28.09
metadata:
  type: project
---
Документ: `liquidation_engine_base/docs/2026-09-26_VIRGINIA_COST_PLAN.md` (блок «🧭 СЕЙЧАС» — читать первым).
Счёт Virginia ≈$38/мес до налога, из них egress $25.2 (V0). V6a: Hetzner Ashburn vs EC2 us-east-1 — паритет (preconf ~19 мс, блоки не отстают).
Кандидаты: **Lightsail $12** (us-east-1, 2 ГБ, 3 ТБ in+out, burstable 20%/vCPU без unlimited) — рекомендация; Linode 2 ГБ DC $12 — запасной.
🆕 **27.09: V8 выполнен** — provision_host.sh → код (=a9899811) → .env pipe → DRY_RUN 10 мин → финальный pg_dump → LIVE; простой ~1.5 мин; EC2 `i-0ca894046af1a6774` + SG + key pair удалены по решению пользователя без суточного окна (отката нет; архив логов/.env/дампа — `/opt/le-base/archive-virginia/`). Пользователь: **от Alchemy отказались полностью**, код почистить позже. **V6b = Lightsail $12.** Хост `le-base` 100.60.101.139 (static), us-east-1c, Ubuntu 24.04, SSH `~/.ssh/id_ed25519_le_base_lightsail`, firewall 22 только с домашнего /32. CLI `ec2-temp-test` получил inline `lightsail-le-base` (без Delete*). Совмещать с Hetzner `pylnist-prod` — отказ (ключи кошельков vs публичные 80/443; на $12 не влезает). IAM-самовыдачу прав через Chrome блокирует классификатор — политику вставляет пользователь.
OVH: аккаунт пользователя — OVH Canada (только Квебек), Vint Hill = OVH US. V8 готов: `scripts/provision_host.sh` (прогнан на Ubuntu 24.04), `requirements.lock.txt`.

**Why:** снизить расходы без потери качества; программа v4 Virginia не трогала.
**How to apply:** после выбора площадки — V8 по сценарию документа; движок никогда не в LIVE на двух машинах. Открыто за пользователем: ключ Alchemy в git (`scripts/results_rpc_stress_test/`), удалить токен Hetzner. Связано: [[project-s23-cost-explorer-prelim-2026-09-26]], [[project-le-base-move-off-aws-2026-09-21]].
