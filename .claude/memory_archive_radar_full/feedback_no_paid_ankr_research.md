---
name: feedback-no-paid-ankr-research
description: Ankr не использовать нигде (исследования, пробы, arb_engine_base — исключение 21.11 ОТМЕНЕНО 22.11) — только бесплатные узлы без ключей
metadata:
  type: feedback
---

Для проб, сканов и любых исследовательских запросов **не использовать платный Ankr** (ключ прода) — так же, как Alchemy ([[feedback_no_alchemy_for_adhoc_checks]]). Только бесплатные источники.

**Why:** владелец 11.10.2026, прервав поиск ключей: «платный ankr не используй!». Ключи прода делят квоту с горячим путём движков.

**How to apply:** дыры в покрытии закрывать бесплатными источниками без ключей: Tenderly gateway (`gateway.tenderly.co/public/<сеть>` — getLogs окном до 200k по всей истории, Polygon), JSON-RPC Blockscout-эксплореров (`<explorer>/api/eth-rpc`, темп ≥ 1 с из-за 429), публичные ключи из chainlist (NodeReal для BNB), свои узлы сетей. Публичный `rpc.ankr.com/<сеть>` без ключа — не платный, но при сомнении убрать и сказать владельцу. Связано: [[project-market-scan-new-engine-2026-10-08]].

**🔄 21.11.2026 исключение (владелец):** для исследований `arb_engine_base` владелец выдал платный Ankr-ключ — лежит в `arb_engine_base/.env` (`ANKR_BASE_HTTP`/`ANKR_BASE_WS`, вне git, chmod 600); «сохрани в проект и запускай на нём». Им пользоваться в `arb_engine_base/research/` (батчи ≤ 100, getLogs окном 25k блоков — ок до 50k, трассировки есть; ≈$20/1M запросов, разбор контракта ≈ 2.5k запросов). Прод-ключ Ankr le-base по-прежнему не трогать. Ключ base_sepolia не разрешён (403). Сразу после выдачи 1–2 мин отдавал 401 «API key not found» — активация.

**⛔ 22.11.2026 исключение ОТМЕНЕНО (владелец, прервав S1):** «убери ankr — используй все имеющиеся наши бесплатные rpc». В arb_engine_base весь RPC — через пул `arb_engine_base/engine/rpc.py` (бесключевые: publicnode, blastapi, Tenderly, mainnet.base.org, base.drpc, 1rpc, meowrpc; возможности замерены `research/s1/rpc_caps.py`). Старые скрипты под Ankr (`k1/niche_map.py`, `k1/arb_filter.py`, `competitors/deep_dive.py`, `k3/preliq_analyze.py`) — не запускать без переноса на `engine.rpc`. Бесплатные ключевые узлы le-base (Infura/dRPC-key/Chainstack/Zan) — квота прода, сюда не брать.
