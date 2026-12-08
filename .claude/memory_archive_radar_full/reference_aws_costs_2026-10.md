---
name: reference-aws-costs-2026-10
description: "Расходы AWS (Cost Explorer, 24.10): июнь–сен $161–179/мес, окт ≈$75; с ноября ≈$109/мес (Ohio ~$47 + Lightsail le-base-44 $44 + НДС 20%); Lightsail small был $0 (бесплатный период) — $44 это новый расход"
metadata:
  node_type: memory
  type: reference
  originSessionId: 0a1253b5-6ea3-4f15-9804-a800e86d7647
  modified: 2026-10-24T19:13:14.898Z
---

Cost Explorer доступен IAM-пользователю `ec2-temp-test` (`aws ce get-cost-and-usage`, $0.01 за вызов); прогноз (`ce:GetCostForecast`) — нет прав. Счета: `aws invoicing list-invoice-summaries --selector ResourceType=ACCOUNT_ID,Value=413095097829` (окно ≤ 1 мес). Номер счёта вида EUINUA… — налог 20% (Tax ≈ 20% от суммы).

Помесячно (с налогом): апр $35.93 · май $62.44 · июн $161.56 · июл $179.35 · авг $178.82 (счёт 02.09) · сен $172.46 (счёт 02.10) · окт на 24.10 $43.57.
Октябрь (1–23, до налога): Ohio c8g.medium $21.90 (551 ч), egress Ohio $8.81 (198 ГБ), публичный IPv4 $2.78, EBS gp3 $1.22, разовый c8g.2xlarge 3.7 ч $1.17; **Lightsail $0** — `small_3_0` le-base шёл бесплатным периодом (558 ч, $0).
С 24.10 18:26 le-base на `le-base-44` `large_3_0` $44/мес — НЕ бесплатный → прогноз с ноября ≈ $91 до налога ≈ **$109/мес** (Ohio ≈ $47 + Lightsail $44, ×1.2). Старый `le-base` и снимок `le-base-pre44-20261024` удалены 24.10 (в политику `le-base-migrate-44` владелец добавил DeleteInstance/DeleteInstanceSnapshot). Hetzner (lec-gnosis, пробы) — отдельный счёт, в AWS не входит.

Связано: [[project_le_base_proliv_2410_rg_stall]], [[project-ohio-egress-cost-breakdown-2026-08-12]].
