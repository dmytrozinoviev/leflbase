"""
AaveAdapter — protocol adapter #1 (Phase A, 2026-06-17).

Strangler-fig wrapper: every method DELEGATES to the existing, battle-tested Aave
code (AavePositionsFetcher, decision_worker._build_liq_calldata, the liq_price/HF
model). No logic is reimplemented or moved, so the live hot path stays byte-identical
while the ProtocolAdapter seam is introduced. Subsequent steps (A1 routing, A2 gate
split) migrate call sites onto this adapter incrementally.

Aave's trigger gate (Chainlink/AaveOracle SVR-apply, ws_lead, gates 10–16) remains in
workers/sniper_gates.py for Phase A; oracle_gate_kind="aave_svr_apply" is the
discriminator A2 will branch on.
"""

from __future__ import annotations

from core.adapters.base import LiqCalldata, ProtocolAdapter


class AaveAdapter(ProtocolAdapter):
    name = "aave"
    oracle_gate_kind = "aave_svr_apply"

    # Bound once on first use — avoids a per-fire import in the <2ms hot path while
    # keeping the import lazy (no sniper_gates ↔ adapters cycle at module load).
    _gate_fn = None

    def __init__(self, *, contract_address: str, operators: list | None = None):
        super().__init__(contract_address=contract_address, operators=operators)
        self._fetcher = None  # lazy AavePositionsFetcher (cold-pool w3)

    # ── seam 2: position / HF model ───────────────────────────────────────────
    def make_fetcher(self, w3, skip_throttle: bool = False):
        """Aave fetcher bound to a caller-supplied Web3 (breakdown owns rotation)."""
        from services.aave_positions_fetcher import AavePositionsFetcher
        return AavePositionsFetcher(w3, skip_throttle=skip_throttle)

    def _get_fetcher(self):
        """Lazily build an AavePositionsFetcher on the central cold RPC pool —
        mirrors position_breakdown_worker._make_cold_fetcher() exactly."""
        if self._fetcher is None:
            from services.rpc_cold_pool import get_cold_w3
            self._fetcher = self.make_fetcher(get_cold_w3())
        return self._fetcher

    def fetch_positions(self, addresses: list[str], batch_size: int = 10) -> dict[str, list]:
        return self._get_fetcher().fetch_multi_user_positions(addresses, batch_size=batch_size)

    # ── seam 3: trigger gate ──────────────────────────────────────────────────
    async def try_execute(self, borrower: str, pos, *args, **kwargs) -> bool:
        # Delegate verbatim to the existing Aave gate chain (Chainlink/AaveOracle
        # SVR-apply). Byte-identical: same function, same args, just dispatched here.
        fn = AaveAdapter._gate_fn
        if fn is None:
            from workers.sniper_gates import _try_execute_aio
            fn = AaveAdapter._gate_fn = _try_execute_aio
        return await fn(borrower, pos, *args, **kwargs)

    def compute_hf(self, pos, collateral_price: float) -> float:
        # Canonical hot-path HF (SKILL.md): price / liq_price.
        lp = getattr(pos, "liq_price", 0.0)
        return (collateral_price / lp) if lp > 0 else float("inf")

    def liq_trigger_price(self, pos) -> float:
        return getattr(pos, "liq_price", 0.0)

    # ── seam 4: calldata ──────────────────────────────────────────────────────
    def build_calldata(
        self,
        result: dict,
        borrower: str,
        collateral_asset: str,
        debt_asset: str,
        debt_to_cover_wei: int,
        swap_path: bytes,
        min_profit_wei: int,
        collateral_symbol: str,
        deadline: int | None = None,
    ) -> LiqCalldata:
        # Delegate to the existing venue-aware encoder (Aerodrome/Fluid/split/uniswap +
        # aToken fallback). It targets the active FlashLiquidator (CONTRACT_ADDRESS),
        # which is exactly self.contract_address for Aave.
        from workers.decision_worker import _build_liq_calldata
        calldata, atoken = _build_liq_calldata(
            result,
            borrower,
            collateral_asset,
            debt_asset,
            debt_to_cover_wei,
            swap_path,
            min_profit_wei,
            collateral_symbol,
            deadline=deadline,
        )
        return LiqCalldata(self.contract_address, calldata, atoken)
