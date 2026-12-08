---
name: project-arbitrum-light-host-ohio-2026-11-17
description: "Лёгкий Arbitrum (A1/M1): если деньги есть — хост в Ohio (us-east-2); задержка не блокер, пробы меряют только объём денег"
metadata:
  node_type: memory
  type: project
  originSessionId: 0ab5971b-20d3-48c0-a9c0-b741a7e9cdc7
  modified: 2026-11-17T09:29:47.079Z
---

Решение владельца 17.11.2026: для лёгкого движка Arbitrum (`liquidation_engine_core/docs/ARBITRUM_LIGHT_2026-11-16.md`)
хост будет в Ohio (us-east-2, ≈2 мс до секвенсера, как v3), если пробы покажут деньги.

**Why:** владелец сказал «если там есть деньги, разместив в огайо конечно. учитывай это» — латентность Hetzner (118 мс) не аргумент против пути.

**How to apply:** в оценках проб (MORPHO365, ARB90, P4, FEED72) не отбрасывать события «в том же блоке / idx 1» как недостижимые; вывод — по $/мес при хосте Ohio. P3 (RTT с US) — формальность, не развилка. Связано: [[project-arbitrum-open-week-2026-11-16]], [[project-arbitrum-probation-until-2026-11-30]].
