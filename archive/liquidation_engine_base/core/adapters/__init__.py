"""Multi-protocol adapter layer (Phase A, 2026-06-17).

See base.ProtocolAdapter for the seam contract and STRATEGY_DECISION.md for rationale.
"""

from core.adapters.base import LiqCalldata, ProtocolAdapter
from core.adapters import registry

__all__ = ["LiqCalldata", "ProtocolAdapter", "registry"]
