"""
SafetyGateFloor — the shared, protocol-agnostic safety gate chain (2026-06-17).

Design: docs/miltiprotocols/2026-06-17_SHARED_SAFETY_GATE_LAYER_DESIGN.md

Runs at the TOP of a NON-Aave adapter's trigger gate, BEFORE any protocol-specific firing
logic. Encodes the universal safety lessons of the Aave gate chain (Gate 0②/9/12b + the
cold-start warm-up guard from the Compound incident) WITHOUT touching the frozen Aave path.

Pure in-memory, no await, target < 1ms (mirrors Aave gate-chain discipline). All
protocol-specific data comes through the SafetyGateProvider seam (the adapter), so this
module knows nothing about Comet / Morpho / Fluid internals.

INVARIANT #1: never imported by / called from Aave. AaveAdapter does NOT subclass
SafetyGateProvider and keeps delegating to sniper_gates._try_execute_aio.
"""

from __future__ import annotations

import time
from typing import NamedTuple

from core.gates import circuit_breaker as _cb
from core.gates import price_sanity as _sanity


class GateResult(NamedTuple):
    ok: bool          # True = passed the floor; False = blocked
    reason: str       # "" when ok, else the blocking gate name (for logs/metrics)


_PASS = GateResult(True, "")


class SafetyGateProvider:
    """Seam a NON-Aave adapter implements so SafetyGateFloor can run the universal gates
    against that protocol's data. All methods have conservative defaults; an adapter
    overrides the ones it can answer precisely. Aave does NOT subclass this."""

    # symbols whose price the position's HF depends on (collateral syms + debt/base)
    def gate_price_symbols(self, pos, record=None) -> list[str]:
        syms = []
        cs = getattr(pos, "collateral_symbol", None)
        ds = getattr(pos, "debt_symbol", None)
        if cs:
            syms.append(cs)
        if ds and ds != cs:
            syms.append(ds)
        return syms

    # the authoritative/confirmed USD price the adapter would price the HF with (None = not ready)
    def confirmed_price(self, sym: str) -> float | None:
        return None

    # is `sym`'s price positively seeded AND fresh (≈ Aave Gate 12b "unseeded blocks")
    def price_is_fresh(self, sym: str, now: float) -> bool:
        p = self.confirmed_price(sym)
        return p is not None and _sanity.is_sane(sym, p)

    # plausibility (delegates to shared bounds; adapters rarely override)
    def price_sane(self, sym: str, price: float | None) -> bool:
        return _sanity.is_sane(sym, price)

    # is the position record itself fresh enough to fire on (≈ Aave Gate 9 stale liq_price)
    def position_fresh(self, pos, now: float) -> bool:
        return True

    # global readiness: the price pipeline for this protocol's core assets is warm
    def engine_warm(self) -> bool:
        return True

    # authoritative on-chain liquidatable check (≈ Aave borderline verify / Compound confirm).
    # None = unavailable (caller decides; the floor does NOT call this — the adapter's own gate
    # owns the on-chain confirm with its latency tuning).
    def is_liquidatable_onchain(self, borrower: str):
        return None


class SafetyGateFloor:
    """Static orchestrator. `check()` returns GateResult; the caller fires only on ok."""

    @staticmethod
    def check(adapter, borrower: str, pos, *, price_symbols=None,
              profit_usd: float | None = None, min_profit_usd: float | None = None,
              is_sweeper: bool = False, confirm_follows: bool = False,
              now: float | None = None) -> GateResult:
        """`confirm_follows=True` — вызывающий гарантирует авторитетный ончейн-confirm
        позиции после пола (Morpho, B1): тогда возраст записи не блокирует — confirm
        перечитает её сам. Остальные шаги пола от этого не зависят."""
        now = now if now is not None else time.time()
        proto = getattr(adapter, "name", "")

        # ── 0. circuit breaker (≈ Aave Gate 0②) ─────────────────────────────────
        blocked, why = _cb.is_blocked(proto, borrower, now)
        if blocked:
            return GateResult(False, f"circuit_breaker:{why}")

        # ── 1. warm-up guard (cold-start protection, Compound incident) ─────────
        if not adapter.engine_warm():
            return GateResult(False, "warmup")

        # ── 2/3. price seeded+fresh & sane (≈ Aave Gate 12b "unseeded blocks") ───
        syms = price_symbols if price_symbols is not None else adapter.gate_price_symbols(pos)
        for sym in syms:
            p = adapter.confirmed_price(sym)
            if not adapter.price_is_fresh(sym, now):
                return GateResult(False, f"price_unseeded:{sym}")
            if not adapter.price_sane(sym, p):
                return GateResult(False, f"price_insane:{sym}")

        # ── 4. record freshness (≈ Aave Gate 9). Sweeper uses fresh on-chain HF → skip. ─
        # Same skip when an authoritative on-chain confirm re-reads the position next (B1).
        if not (is_sweeper or confirm_follows) and not adapter.position_fresh(pos, now):
            return GateResult(False, "stale")

        # ── 5. profit/dust (≈ Aave Gate 5) ──────────────────────────────────────
        if profit_usd is not None and min_profit_usd is not None and profit_usd < min_profit_usd:
            return GateResult(False, "low_profit")

        return _PASS
