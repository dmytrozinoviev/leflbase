"""
core.gates — protocol-agnostic Safety Gate Floor for NON-Aave adapters.

Design: docs/miltiprotocols/2026-06-17_SHARED_SAFETY_GATE_LAYER_DESIGN.md
Incident that motivated it: docs/miltiprotocols/2026-06-17_COMPOUND_COLDSTART_FALSE_FIRE_INCIDENT.md

⚠ INVARIANT #1 — the live Aave path is FROZEN. This package MUST NOT import
workers.sniper_gates and is NEVER called from AaveAdapter / _try_execute_aio. It encodes
the *lessons* of the Aave gate chain as a reusable floor that new protocols
(Compound/Morpho/Fluid) pass through BEFORE their protocol-specific logic.
"""
