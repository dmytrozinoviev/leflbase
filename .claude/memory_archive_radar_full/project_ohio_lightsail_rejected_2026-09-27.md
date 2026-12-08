---
name: project-ohio-lightsail-rejected-2026-09-27
description: "Lightsail $12 для v3/Ohio замерен 27.09 и отвергнут — под ним t3.small Cascade Lake, presign 5.2 мс против 2.5 на c8g; сеть до секвенсера паритет"
metadata:
  node_type: memory
  type: project
  originSessionId: 3b65eb3b-e635-40a7-9c7d-5d09c9196d18
  modified: 2026-09-27T10:33:06.846Z
---

27.09.2026 пользователь спросил: le-base уехал на Lightsail $12 (трафик в тарифе), почему не v3. Замер одноразовым
`small_3_0` в us-east-2b (AZ `use2-az2` = как прод), стенд удалён.

- Под Lightsail $12 — **`t3.small`** (Xeon Platinum 8259CL, 1 ядро HT, база 20%/vCPU, unlimited нет).
- Сеть: TCP до `arb1-sequencer` паритет с EC2 (1.1–2.1 мс); JSON-RPC keep-alive 2.79 против 2.13 мс (CPU).
- `_try_presign` p50 **5.2 мс** против 2.50 на c8g.medium (+110%), порог S25 3.7 мс провален; Python-работа ×2.
- Нагрузка Ohio: 15% ядра Graviton4, трафик in+out ~530 ГБ/мес (в 3 ТБ влез бы). Экономия была бы $24–34/мес.

**Why:** горячий путь медленнее на ~3.4 мс — больше, чем мы берегли, оставаясь у прямого секвенсера.
**How to apply:** не предлагать Lightsail для v3 снова (все его бандлы — burstable x86; `c_large_1_0` $42 не дешевле).
Рычаг Ohio — RI/SP (S2b). Временная IAM-политика `lightsail-ohio-probe` (us-east-2) — пользователь должен удалить.
Связано: [[project-v3-resources-stay-on-aws-2026-09-21]], [[project-s24-arm-graviton4-faster-than-x86]], [[cpu-throttle-root-cause]].
