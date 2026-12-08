"""
Opportunity Cache — Stage 12 deduplication.

⚠️ DORMANT (P2 #10, verified 2026-05-30): used only by unified_opportunity_engine, which
is itself dormant (uoe_worker disabled). Dead code, not a leak. See UOE header.

Prevents submitting the same opportunity twice.
Key = hash(strategy + asset + price_level bucket).
TTL = OPPORTUNITY_TTL_SEC (from config, default 5s).

Thread-safe via a simple dict + lock.
"""
import threading
import time

import config

OPPORTUNITY_TTL: float = getattr(config, "UOE_OPPORTUNITY_TTL", 5.0)


class OpportunityCache:
    """Thread-safe deduplication cache with TTL expiry."""

    def __init__(self, ttl: float = OPPORTUNITY_TTL):
        self._ttl  = ttl
        self._seen: dict[str, float] = {}   # key → expires_at
        self._lock = threading.Lock()

    def is_duplicate(self, opp) -> bool:
        """
        Returns True if a similar opportunity was already seen within TTL.
        Registers the opportunity if it is new.
        """
        key = self._make_key(opp)
        now = time.time()

        with self._lock:
            self._cleanup(now)
            if key in self._seen and self._seen[key] > now:
                return True
            self._seen[key] = now + self._ttl
            return False

    def _make_key(self, opp) -> str:
        """
        Deduplication key: strategy + asset + profit bucket (nearest $5).
        Two opportunities are 'same' if same strategy + asset + similar profit size.
        """
        profit_bucket = int(opp.expected_profit_usd / 5) * 5
        capital_bucket = int(opp.capital_required_usd / 1_000) * 1_000
        return f"{opp.strategy}:{opp.asset}:{profit_bucket}:{capital_bucket}"

    def _cleanup(self, now: float) -> None:
        """Remove expired entries (called under lock)."""
        expired = [k for k, exp in self._seen.items() if exp <= now]
        for k in expired:
            del self._seen[k]

    def size(self) -> int:
        with self._lock:
            return len(self._seen)


# Module-level singleton used by UnifiedOpportunityEngine
_cache = OpportunityCache()


def is_duplicate(opp) -> bool:
    return _cache.is_duplicate(opp)


def cache_size() -> int:
    return _cache.size()
