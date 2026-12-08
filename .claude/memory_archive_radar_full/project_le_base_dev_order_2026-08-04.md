---
name: project-le-base-dev-order-2026-08-04
description: "le-base development order — engine locally first, then us-east-1 server + P2P peer"
metadata: 
  node_type: memory
  type: project
  originSessionId: c4559dc7-1e04-45d6-8943-a3496fefa651
  modified: 2026-08-04T15:25:12.396Z
---

Порядок работы над `le-base/` (решено 2026-08-04): сначала собирать сам движок
локально, инфраструктуру (постоянный сервер в `us-east-1` + P2P-пир к Base
bootnode'ам) поднимать позже, отдельным шагом.

**Контекст на момент решения:**
- Precheck закрыт: [[project-base-precheck-2026-08-03]] (Aave/Morpho/Compound все captured/liquidatable, зелёный свет на le-base)
- Sequencer location разведка закрыта: [[project-base-sequencer-location]] — Base P2P-инфраструктура в AWS `us-east-1`, НЕ colocated с текущим Ohio (`us-east-2`) сервером
- 2026-08-04 реальным тестовым EC2-инстансом (t3.micro, us-east-1, default AZ, поднят и снесён в рамках этой же сессии) подтверждён sub-1ms RTT до всех 5 bootnode — эмпирическое доказательство, что переезд в us-east-1 даёт тот же класс latency, что дал переезд в Ohio для Arbitrum
- Открытый вопрос (не блокирующий): multi-AZ сравнение (какая из 6 AZ ID в us-east-1 минимальна) не сделан — низкий ROI, разница между AZ на фоне уже sub-1ms несущественна

**Why:** сервер + P2P-пир (op-node/reth к bootnode'ам) нужны только для детекции unsafe-блоков (competitive edge слой) — без готового движка сама детекция бесполезна. Дешевле и быстрее итерировать на логике движка локально, не тратясь на постоянную инфраструктуру, пока движок не готов к бою.

**How to apply:** если в новой сессии возникнет вопрос "что дальше по le-base" — не предлагать поднимать сервер/пир раньше, чем локальный движок дойдёт до рабочего состояния. AZ-тюнинг (§4 в [[project-base-sequencer-location]]) — низкий приоритет, делать только если реально понадобится выжать последние доли ms перед прод-деплоем.
