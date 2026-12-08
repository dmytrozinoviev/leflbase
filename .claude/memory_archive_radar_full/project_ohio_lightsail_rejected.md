---
name: project-ohio-lightsail-rejected
description: "Переезд v3 Ohio на Lightsail $12 (и t4g.small) уже замерен и отвергнут 26–27.09 (presign ×2, нагрузка 0.3–0.35 vCPU при базе 0.4 без unlimited); 25.10 повторный бенчмарк подтвердил ×2.2"
metadata:
  node_type: memory
  type: project
  originSessionId: a7b31416-4290-4cfe-a92d-627e903ec7a0
  modified: 2026-10-25T10:15:31.245Z
---

- 27.09: одноразовый Lightsail `small_3_0` в us-east-2b (та же AZ) — сеть паритет, но `_try_presign` 5.2 мс против 2.5 на c8g (+110%), JSON-RPC +0.66 мс, обычный Python ×2 → нагрузка ≈0.3–0.35 vCPU при базе 0.4 (20%/vCPU, без unlimited). Вердикт ❌ — `liquidation_engine_v4/docs/07_SESSION_PLAN.md` ~стр. 3755 (426e9208).
- 26.09: t4g.small (Graviton2) — presign +81% к c6i → ❌ (801a3357, `08_BASELINE.md`).
- Май 2026: t3.medium burstable (standard, 150% CPU, соседи) — кредиты 0, steal 80%, таймауты attack_refresh → ресайз в c6i.xlarge 26.05 ([[cpu-throttle-root-cause]]).
- 25.10 повтор: синтетический Python-бенч Ohio 0.229 с против le-base-44 (Xeon 8259CL) 0.513 с; Ohio CPU 29 дн. в среднем 14.8% ядра, худшие 30 мин 27%, крах 07.10 21.5%.

**Why:** 25.10 я предложил Lightsail, не проверив прошлые замеры; владелец вспомнил майский тротлинг.
**How to apply:** не предлагать Lightsail/T-серию для v3 Ohio как «потянет» — отвечать ссылкой на этот замер. Дешевле Ohio = только удалить движок или RI/SP на c8g.medium (если движок держим ≥ года).
