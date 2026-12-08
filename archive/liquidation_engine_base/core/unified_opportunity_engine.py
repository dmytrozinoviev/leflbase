"""
Unified Opportunity Engine (UOE) — Stage 12.

⚠️ DORMANT (P2 #10, verified 2026-05-30): no live producer or consumer.
uoe_worker / uoe_arb_dispatcher are DISABLED in main.py (commented, v18), and all arb
workers that fed RAW_OPPORTUNITY (oracle_arb, cross_dex_arb, perp_liq_arb, backrun) are
disabled too. EXECUTION_PATHS_SIMPLIFIED=True. The only live reference is tg/bot.py's
get_engine() for read-only stats. No memory growth (no producer) — this is dead code, not
a leak. Re-enable together with the arb workers + uoe_worker if/when those return.

Aggregates opportunities from all strategies, scores, deduplicates,
enforces strategy share limits, and pushes ranked opportunities to
ranked_opportunity_queue for execution.

Pipeline:
  RAW_OPPORTUNITY event
  ↓
  validate (TTL, profit > 0)
  ↓
  capital_allocator (scale if over limit, check profit > gas×2)
  ↓
  deduplication (opportunity_cache)
  ↓
  unified_score (unified_scorer)
  ↓
  strategy_share_limit (MAX_STRATEGY_SHARE = 60%)
  ↓
  ranked_opportunity_queue
  ↓
  strategy_stats update (DB)
"""
import threading
import time
from collections import defaultdict, deque
from typing import Optional

import config

from analysis.opportunity_base import (
    BaseOpportunity,
    RankedOpportunity,
    STRATEGY_PRIORITY,
    STRATEGY_LIQUIDATION,
)
from analysis.unified_scorer import calculate_unified_score
from analysis.capital_allocator import maybe_scale, check_min_profit_vs_gas, check_slippage
from cache.opportunity_cache import is_duplicate
try:
    from queues.ranked_opportunity_queue import add_ranked
except ImportError:
    def add_ranked(*a, **kw): pass  # queue removed — no-op

# Max age of an opportunity before it is discarded
OPPORTUNITY_TTL: float = getattr(config, "UOE_OPPORTUNITY_TTL", 5.0)

# Max share any single strategy can have in the ranked queue
MAX_STRATEGY_SHARE: float = getattr(config, "UOE_MAX_STRATEGY_SHARE", 0.60)

# Cooldown between executions (ms) — prevents multiple tx per Base block (~2000ms).
# Was 150.0 on Arbitrum (block ~250ms) — same ratio (0.6× block time) scaled to Base.
EXECUTION_COOLDOWN_MS: float = getattr(config, "UOE_EXECUTION_COOLDOWN_MS", 1200.0)

# Rolling window (seconds) for strategy share calculation
_SHARE_WINDOW_SEC = 60.0


class UnifiedOpportunityEngine:
    """
    Scores, deduplicates, and ranks all incoming opportunities.

    Thread-safe: subscribe() calls arrive from multiple strategy worker threads.
    """

    def __init__(self):
        self._lock = threading.Lock()

        # Strategy → deque of timestamps for share limiting
        self._strategy_times: dict[str, deque] = defaultdict(lambda: deque())

        # Session statistics per strategy
        self._stats: dict[str, dict] = defaultdict(lambda: {
            "raw_received":   0,
            "passed":         0,
            "deduplicated":   0,
            "ttl_expired":    0,
            "profit_rejected": 0,
            "share_limited":  0,
        })

    def handle_raw_opportunity(
        self, opp: BaseOpportunity
    ) -> Optional[RankedOpportunity]:
        """
        Process one raw opportunity through the full UOE pipeline.

        Returns RankedOpportunity if it passes all checks, None otherwise.
        Liquidation opportunities are tracked for stats but NOT pushed to ranked_queue
        (liquidations use opportunity_queue hot path in decision_worker/execution_worker).
        """
        with self._lock:
            st = self._stats[opp.strategy]
            st["raw_received"] += 1

        # ── TTL check ────────────────────────────────────────────────────────
        age = time.time() - opp.created_at
        if age > OPPORTUNITY_TTL:
            with self._lock:
                self._stats[opp.strategy]["ttl_expired"] += 1
            return None

        # ── Profit sanity ────────────────────────────────────────────────────
        if opp.expected_profit_usd <= 0:
            with self._lock:
                self._stats[opp.strategy]["profit_rejected"] += 1
            return None

        # ── Capital allocation ───────────────────────────────────────────────
        opp = maybe_scale(opp)

        # Risk controls
        if not check_min_profit_vs_gas(opp):
            with self._lock:
                self._stats[opp.strategy]["profit_rejected"] += 1
            return None

        if not check_slippage(opp):
            with self._lock:
                self._stats[opp.strategy]["profit_rejected"] += 1
            return None

        # ── Deduplication ────────────────────────────────────────────────────
        if is_duplicate(opp):
            with self._lock:
                self._stats[opp.strategy]["deduplicated"] += 1
            return None

        # ── Unified scoring ──────────────────────────────────────────────────
        score    = calculate_unified_score(opp)
        priority = STRATEGY_PRIORITY.get(opp.strategy, 10)

        ranked = RankedOpportunity(
            base=opp,
            unified_score=score,
            strategy_priority=priority,
        )

        # ── Strategy share limit ─────────────────────────────────────────────
        # Liquidation stats are tracked but liquidations use their own queue.
        if opp.strategy != STRATEGY_LIQUIDATION:
            if not self._check_strategy_share(opp.strategy):
                with self._lock:
                    self._stats[opp.strategy]["share_limited"] += 1
                return None

            # Push to ranked queue for arb dispatcher
            added = add_ranked(score, ranked)
            if added:
                self._record_strategy_time(opp.strategy)

        with self._lock:
            self._stats[opp.strategy]["passed"] += 1

        return ranked

    def _check_strategy_share(self, strategy: str) -> bool:
        """
        Returns False if this strategy already occupies > MAX_STRATEGY_SHARE
        of recent opportunities in the last 60s window.
        """
        now    = time.time()
        cutoff = now - _SHARE_WINDOW_SEC

        with self._lock:
            # Prune old entries across all strategies
            total = 0
            strategy_count = 0
            for strat, times in self._strategy_times.items():
                while times and times[0] < cutoff:
                    times.popleft()
                total += len(times)
                if strat == strategy:
                    strategy_count = len(times)

            if total == 0:
                return True

            share = strategy_count / total
            return share < MAX_STRATEGY_SHARE

    def _record_strategy_time(self, strategy: str) -> None:
        """Record that this strategy produced an opportunity now."""
        with self._lock:
            self._strategy_times[strategy].append(time.time())

    def get_stats(self) -> dict:
        """Return per-strategy session statistics."""
        with self._lock:
            return {s: dict(v) for s, v in self._stats.items()}

    def get_strategy_shares(self) -> dict[str, float]:
        """Return current strategy share (last 60s window)."""
        now    = time.time()
        cutoff = now - _SHARE_WINDOW_SEC

        with self._lock:
            counts: dict[str, int] = {}
            for strat, times in self._strategy_times.items():
                while times and times[0] < cutoff:
                    times.popleft()
                counts[strat] = len(times)

        total = sum(counts.values())
        if total == 0:
            return {}
        return {s: c / total for s, c in counts.items() if c > 0}


# Module-level singleton
_engine: Optional[UnifiedOpportunityEngine] = None


def get_engine() -> UnifiedOpportunityEngine:
    global _engine
    if _engine is None:
        _engine = UnifiedOpportunityEngine()
    return _engine
