---
name: reference-le-base-rpc-map
description: "Карта RPC le-base — .claude/RPC_MAP.md: узлы, горячие/холодные пути, ярусы KT (ключи — запас по остатку бюджета), RPC_BUDGET/матрица, замер 02.11"
metadata:
  type: reference
---

Полная карта RPC le-base (Base) — **`.claude/RPC_MAP.md`** (02.11): инвентарь узлов с лимитами, горячие пути (рассылка, confirm Ankr, receipt/read Chainstack, опрос flashblocks Chainstack, Denim publicnode), холодные пулы и их выбор, WS (dRPC — не видны счётчику), бюджет/потолки, замер-база, открытые резервы P3–P6.
Устройство в двух строках: `services/rpc_tiers.py` — ярус 0 бесключевые → 1 ключевые по `used/cap` суток (закрытые мимо) → 2 base.org; работает в protocol/cold/logs/oracle/attack (`RPC_KEYS_FALLBACK_ONLY`). Учёт — `services/rpc_budget.py` (`[RPC_BUDGET]` и матрица `data/rpc_budget_matrix.jsonl` раз в 10 мин — `RPC_BUDGET_REPORT_SEC=600` постоянно, решение владельца 02.11; разбор `scripts/rpc_matrix_report.py N --sum`, 6 окон = час). Голова оракула/svr_apply — из потока newHeads (`services/local_head.py`, `[LOCAL_HEAD]`); поллеры AnswerUpdated слиты (`[ORACLE_TX] 300s mode=merged`).
Ключевые факты: base.org делит лимит с mainnet-preconf (нагрузка туда слепит опрос flashblocks); preconf не отдаёт eth_getLogs никогда; mainnet-sequencer — только отправка (403 на прогреве — норма); blastapi getLogs ≤10 блоков; Chainstack #1 выжжен до ≈19.11.
**How to apply:** перед любой правкой пулов/ключей — читать RPC_MAP.md и снимать матрицу «до»; после выкладки — матрица «после» и обновить RPC_MAP.md §5–§7 в той же сессии. Правило — [[feedback-rpc-keys-fallback-only-cold]]; история — [[project-rpc-budget-2026-11-02]].
