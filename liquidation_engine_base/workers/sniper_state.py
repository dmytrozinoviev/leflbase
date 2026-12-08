"""
sniper_state — shared constants for the sniper hot-path modules.

Фаза 0 (sync): holds only the cross-module constants that multiple sniper_*
modules need. Module-level mutable state lives inside each module that owns it.

Фаза 1/2 (async): this will grow to hold aiohttp sessions, asyncio locks, and
the single event-loop reference once the hot path is fully async.
"""

# ── Per-tick limits ────────────────────────────────────────────────────────────
MAX_TX_PER_TICK         = 3    # max txs per asset per price tick
MAX_CANDIDATES_PER_TICK = 10   # cap on scored candidates tried per tick

# ── Pre-compute freshness ──────────────────────────────────────────────────────
PRE_COMPUTE_TTL     = 180    # seconds — skip pre_calldata older than this
LIQ_PRICE_MAX_AGE_SEC = 120.0  # gate 9: block fire if liq_price stale > this

# ── Price drift ───────────────────────────────────────────────────────────────
PRICE_DRIFT_MAX = 0.02    # 2% — skip pre_calldata if debt price drifted more

# ── Periodic logging ──────────────────────────────────────────────────────────
SKIP_LOG_INTERVAL = 60.0   # seconds between skip-counter log dumps
