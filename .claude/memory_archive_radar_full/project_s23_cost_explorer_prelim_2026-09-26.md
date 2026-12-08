---
name: project-s23-cost-explorer-prelim-2026-09-26
description: Предварительная сверка счёта AWS 26.09 — ставки плана подтверждены; egress Virginia le-base ~$27/мес больше прогноза Ohio
metadata:
  type: project
---
Cost Explorer работает из-под `ec2-temp-test` (aws ce get-cost-and-usage). Август: $178.81 = usage $149.02 + tax 20%.
Сверено: c6i.large $0.085/ч, egress $0.09/ГБ, Ohio до рефакторинга 29–31 ГБ/сут, после Compound off 18.9 ГБ/сут (25.09).
Эффект 5 флагов и c8g.medium в CE увидим с 27–28.09 (лаг ~сутки). Полная S23 — ~26.10.

🔴 Virginia (le-base, us-east-1): egress 8.8–10.3 ГБ/сут ≈ $27/мес + t3.micro $7.6 + IPv4 + EBS ≈ $40/мес до налога — больше Ohio после v4; программа v4 его не трогала. Free tier 100 ГБ общий на аккаунт.
Прогноз аккаунта после S25: ~$86 до налога / ~$103 с налогом.

**Why:** пользователь хочет снижать расходы без потери качества; следующий рычаг — egress Virginia и Savings Plan (S2b).
**How to apply:** при разговоре о расходах считать весь аккаунт (Ohio+Virginia+налог 20%), не только Ohio. См. [[project-v4-egress-result-2026-09-26]].
