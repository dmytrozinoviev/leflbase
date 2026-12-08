---
name: feedback-deploy-ships-pending-commits
description: "arb_engine_base deploy rsyncs the whole tree — before deploying, check git log for committed-but-NOT-deployed changes (25.11 KEY deploy silently shipped S16 §19 full_shed)"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 0d7e1201-0cf6-4b20-9fcf-227550fd89fb
  modified: 2026-11-25T12:06:15.462Z
---

`ops/deploy_le_base44.sh` копирует всё рабочее дерево (код + config/engine.json). 25.11 08:38 моя выкладка KEY (ключевой
ярус RPC) заодно выложила закоммиченный S16 §19 (`05302d39`, `orders.full_shed` ВКЛ, повтор отправки ВЫКЛ), помеченный
«НЕ выложено — рестарт в следующей сессии»; я не сказал владельцу ≈3.5 ч.

**Why:** решение о выкладке каждой правки — за владельцем; чужая «ждущая» правка меняет поведение ордеров на деньгах и
путает замеры (что дало KEY, а что §19).
**How to apply:** перед выкладкой — `git log` с последней выкладки и `diff` локального config/engine.json с серверным
(`/opt/arb-engine/config/engine.json`); всё лишнее назвать владельцу до `--restart` или выложить только своё.
Связано: [[project-arb-keyed-rpc-probe-2026-11-25]].
