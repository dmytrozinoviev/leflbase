"""
ProtocolAdapter — the protocol-specific seam (Phase A, 2026-06-17).

Pivot rationale: liquidator_market_analysis/arbitrum/STRATEGY_DECISION.md. The engine's
moat (low-latency broadcast, multi-path RPC) only pays on DIRECT/FIFO markets. Aave's
edge is dead (SVR recaptures ~96% on Arbitrum, much less on Base — see
le-base/docs/PRECHECK_BASE_2026-08-03.md). To aim that moat at Compound/Morpho/Fluid we
keep ONE engine and isolate everything that differs per lending protocol behind this
interface.

What stays protocol-AGNOSTIC (reused 100%, not touched by adapters):
    sniper_loop, sniper_broadcast (multi-path), wallet/nonce, kill_switch,
    rpc_cold_pool / rpc_logs_pool, receipt_collector, latency_tracker.

What is protocol-SPECIFIC (the four seams below):
    1. discovery       — borrower events differ per protocol
    2. position / HF   — Multicall shape + liq_price formula differ
    3. trigger gate    — Aave=Chainlink/AaveOracle SVR-apply; Morpho=per-market oracle;
                         Fluid=Chainlink-on-block; Compound=Comet price feed
    4. calldata        — each protocol has its own FlashLiquidator OP / contract

Strangler-fig: Aave is adapter #1 and DELEGATES to the existing battle-tested code
rather than reimplementing it, so the live hot path stays byte-identical while the
seam is introduced. New protocols implement the same four methods from scratch.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class LiqCalldata:
    """Result of seam 4 — a ready-to-sign liquidation call.

    contract_address: the FlashLiquidator(Protocol) to send to for THIS protocol.
                      The hot path signs/broadcasts to this address as-is.
    calldata:         abi-encoded call (the protocol OP is encoded in the selector).
    atoken_calldata:  Aave-only receiveAToken fallback (LST freeze / oracle incident);
                      None for protocols without an aToken model.
    """
    contract_address: str
    calldata: bytes
    atoken_calldata: bytes | None = None


class ProtocolAdapter(ABC):
    """One instance per supported lending protocol. Built and registered at startup
    by core.adapters.registry. Holds protocol identity + isolation (operator keys,
    contract address); exposes the four protocol-specific seams.

    Phase A scope: the interface + an Aave implementation that delegates. Routing the
    live workers through it (A1), splitting the oracle gate behind oracle_gate (A2),
    and assigning operator keys (A3) are separate, individually-verified steps.
    """

    #: protocol identifier — matches config.SUPPORTED_PROTOCOLS entries and Position.protocol
    name: str = "base"

    #: trigger-gate kind. Phase A keeps Aave's gate in sniper_gates; this is the
    #: discriminator the gate code will branch on in A2. e.g. "aave_svr_apply",
    #: "morpho_market_oracle", "fluid_chainlink_block", "compound_comet_feed".
    oracle_gate_kind: str = "none"

    def __init__(self, *, contract_address: str, operators: list | None = None):
        self._contract_address = contract_address
        # DEDICATED LocalAccount wallets for this protocol (nonce isolation, A3).
        # Each protocol fires only from its own wallets so its nonce sequence never
        # collides with another protocol's. Bound by registry.assign_operators() from
        # config.PROTOCOL_OPERATOR_KEYS. Empty = no wallets provisioned → does not fire
        # (Aave reuses the existing primary + OPERATOR_KEY_1..4, so it is never empty).
        self._operators = list(operators or [])
        # A3 lane split: the shared-execution_state primary (the global PRIVATE_KEY
        # account, lane 0 in sniper) vs the op_pool lanes (independent nonce). Only the
        # protocol whose wallet set includes PRIVATE_KEY has a shared primary (Aave);
        # every other protocol fires PURELY from op_pool wallets (lane 0 must never fall
        # back to the Aave primary). Set by registry.assign_operators().
        self._primary_account = None

    # ── identity / isolation ────────────────────────────────────────────────
    @property
    def contract_address(self) -> str:
        """FlashLiquidator(Protocol) target for this protocol's liquidations."""
        return self._contract_address

    @property
    def operators(self) -> list:
        """All dedicated wallets for this protocol (A3). Empty = not provisioned."""
        return self._operators

    def set_operators(self, operators: list) -> None:
        self._operators = list(operators or [])

    @property
    def primary_account(self):
        """Shared-execution_state primary (lane 0) — Aave only; None for op_pool-only protocols."""
        return self._primary_account

    def set_primary_account(self, account) -> None:
        self._primary_account = account

    @property
    def pool_operators(self) -> list:
        """op_pool lane wallets (independent nonce) = all operators minus the shared
        primary. For Aave: OPERATOR_KEY_1..4. For other protocols: all their wallets."""
        p = self._primary_account
        ops = self._operators
        # V6 (30.10): выделенная полоса пачки — мимо обычных выстрелов (её nonce держат «стоящие» tx)
        import config
        if getattr(config, "V6_BATCH_ENABLED", False) and getattr(config, "V6_LANE", ""):
            ops = [a for a in ops if a.address.lower() != config.V6_LANE.lower()]
        # VTL (06.11): доп. полосы условных пачек VT6 — мимо (nonce держит условная пачка до N*+запас)
        if getattr(config, "V6_BATCH_ENABLED", False) and getattr(config, "V6_VT_ENABLED", False):
            extra = set(getattr(config, "V6_VT_EXTRA_LANES", ()) or ())
            if extra:
                ops = [a for a in ops if a.address.lower() not in extra]
            # LEFT (13.11): полоса остатков Atlas — тоже мимо (её nonce держит своя условная цепочка)
            left = str(getattr(config, "V6_VT_LEFT_LANE", "") or "").lower()
            if left:
                ops = [a for a in ops if a.address.lower() != left]
        # VT2 (05.11): полоса стоящей условной tx пути 2 — тоже мимо (nonce занят до истечения/посадки)
        if getattr(config, "VT2_ENABLED", False) and getattr(config, "VT2_LANE", ""):
            ops = [a for a in ops if a.address.lower() != config.VT2_LANE.lower()]
        # MVT (06.11): полоса условных tx Moonwell — мимо (nonce держит цепочка до посадки/истечения)
        if getattr(config, "MW_VT_ENABLED", False) and getattr(config, "MW_VT_LANE", ""):
            mvt = {config.MW_VT_LANE.lower()} | set(getattr(config, "MW_VT_ALL_LANES", ()) or ())   # MV2L: обе полосы
            ops = [a for a in ops if a.address.lower() not in mvt]
        # MCV (17.11): полоса условных tx пополнения кэша Moonwell — мимо (nonce держит цепочка)
        mcv = set(getattr(config, "MW_CV_ALL_LANES", ()) or ())
        if mcv:
            ops = [a for a in ops if a.address.lower() not in mcv]
        # LB6 (06.11): явное исключение (выключенные полосы с пустым балансом)
        excl = set(getattr(config, "OP_POOL_EXCLUDE", ()) or ())
        if excl:
            ops = [a for a in ops if a.address.lower() not in excl]
        if p is None:
            return ops
        return [a for a in ops if a.address != p.address]

    # ── seam 1: discovery ─────────────────────────────────────────────────────
    # In Phase A discovery thread lifecycle stays in main.py; this declares the
    # protocol's discovery so wiring can migrate incrementally. Returning None means
    # "discovery is still wired the legacy way in main.py" (Aave).
    def discovery_spec(self) -> dict | None:
        """Optional descriptor of this protocol's borrower-discovery sources
        (event topics, scanner factories). None = legacy main.py wiring (Aave)."""
        return None

    # ── seam 2: position / HF model ───────────────────────────────────────────
    @abstractmethod
    def make_fetcher(self, w3, skip_throttle: bool = False):
        """Build this protocol's positions-fetcher bound to a caller-supplied Web3.

        The breakdown worker owns RPC selection / 429-rotation and just needs the
        right fetcher TYPE per protocol — so it calls make_fetcher(w3) instead of
        constructing AavePositionsFetcher directly. The returned object must expose
        fetch_user_positions(addr) and fetch_multi_user_positions(addrs, batch_size)."""

    @abstractmethod
    def fetch_positions(self, addresses: list[str], batch_size: int = 10) -> dict[str, list]:
        """High-level fetch on the central cold pool → {checksum_address: [record, …]}.

        Each record is the protocol's native decoded position dict (best
        collateral/debt pair + hf + liq_price + liq_bonus …) that the breakdown
        worker turns into a Position(protocol=self.name). Raises on RPC failure so
        the caller can rotate providers (mirrors AavePositionsFetcher contract).
        For callers managing their own w3/rotation, use make_fetcher() instead."""

    @abstractmethod
    def compute_hf(self, pos, collateral_price: float) -> float:
        """Cheap in-memory HF for the hot path. Canonical form: price / liq_price."""

    @abstractmethod
    def liq_trigger_price(self, pos) -> float:
        """Collateral USD price at which HF crosses 1.0 — the gate trigger level."""

    # ── seam 3: trigger gate ──────────────────────────────────────────────────
    @abstractmethod
    async def try_execute(self, borrower: str, pos, *args, **kwargs) -> bool:
        """Run this protocol's trigger-gate chain and fire if every gate passes.
        Returns True iff a TX was broadcast.

        This is the protocol-specific heart (oracle_gate_kind): Aave delegates to the
        existing sniper_gates._try_execute_aio (Chainlink/AaveOracle SVR-apply gate,
        ws_lead, borderline, gates 0–16). New protocols implement their own oracle
        trigger — Compound (Comet price feed), Morpho (per-market oracle), Fluid
        (Chainlink-on-block) — while REUSING the shared primitives those gates call
        into (try_claim, allocate_nonce, _fire_async_coro / multi-path broadcast,
        kill-switch). The caller selects the adapter via get_adapter_for(pos), so the
        Aave hot path is byte-identical (same function, same args, just dispatched)."""

    # ── seam 4: calldata ──────────────────────────────────────────────────────
    @abstractmethod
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
        """Encode the liquidation call for this protocol's FlashLiquidator OP.

        Signature mirrors the legacy decision_worker._build_liq_calldata 1:1 so the
        call sites change only the dispatch (get_adapter_for(pos).build_calldata(…))
        and stay byte-identical for Aave. The caller selects the adapter by
        pos.protocol; encoding uses the explicit fields. `result` is the
        profit_simulator dict (carries swap_venue, aero_max_usd, …)."""
