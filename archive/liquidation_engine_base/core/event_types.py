PRICE_UPDATE = "PRICE_UPDATE"
HF_BATCH = "HF_BATCH"
EXECUTION_SUCCESS = "EXECUTION_SUCCESS"
FRAGILITY_UPDATE = "FRAGILITY_UPDATE"
HF_CROSS = "HF_CROSS"

# Stage 12 — Unified Opportunity Engine
# RAW_OPPORTUNITY still has a live publisher (decision_worker.py) even though its only
# consumer, core/unified_opportunity_engine.py, is dormant (no arb workers feed it) —
# tg/bot.py reads UOE's accumulated stats read-only. Keep this constant.
RAW_OPPORTUNITY = "RAW_OPPORTUNITY"  # emitted by decision_worker for UOE analytics/stats

# Stage 14 — Aave State Transition Engine
AAVE_STATE_UPDATE = "AAVE_STATE_UPDATE"  # emitted by aave_state_listener on Aave events

# Stage 19 — Orderflow Strategy Layer
ORACLE_PRE_UPDATE = "ORACLE_PRE_UPDATE"  # oracle round just updated → predicted HF pre-signals

# Stage 20 — Fast Oracle Gap Detection (Uniswap V3 WebSocket)
DEX_PRICE_UPDATE = "DEX_PRICE_UPDATE"  # emitted by uniswap_ws_worker on Swap event; triggers oracle_arb_worker