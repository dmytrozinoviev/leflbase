---
name: reference-server-options-2026-11-29
description: Замер серверов для arb_engine_base 29.11 — Lightsail c_large_1_0 (=c5.large) $42 ×1.6 к текущему; EC2 c8g.large ×2.7, но с платным трафиком ≈$80–110/мес
metadata:
  type: reference
---

29.11.2026 одинаковый набор (research/d29/bench_parts, bench_a), us-east-1, временные машины удалены:
- текущий Lightsail `large_3_0` (Xeon 8259CL 2.5 ГГц, burstable, $44): tri 62–71 мс, слой A 1040–1130 мс, подпись 155–204 мкс.
- Lightsail `c_large_1_0` = **c5.large** (8275CL 3.0 ГГц, 1 ядро+HT, без кредитов, 4 ГБ, 5 ТБ трафика, **$42**): 41 / 680 / 105.
- EC2 `c8g.large` Graviton4 (2 ядра): 24 / 395 / 76 — но трафик платный: 250–600 ГБ/мес → ≈ $80–110/мес всего.
Исходящий трафик движка без le-base ≈ 8 ГБ/сут (с le-base 15–33). Lightsail `c_xlarge_1_0` $84 — если вернуть le-base на ту же машину.
Права: локальный AWS CLI `ec2-temp-test` может create/delete Lightsail и EC2 (нет ssm:GetParameter — AMI через describe-images owner 099720109477).
Связано: [[project-day-review-2026-11-29]], [[project-ohio-egress-cost-breakdown-2026-08-12]], [[project-s24-arm-graviton4-faster-than-x86]].
