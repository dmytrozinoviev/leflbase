"""
Adapter registry (Phase A, 2026-06-17).

Single source of truth for "which ProtocolAdapter handles protocol X". Built once at
startup from config (SUPPORTED_PROTOCOLS / PROTOCOL_CONTRACTS / PROTOCOL_OPERATOR_KEYS).
Call sites resolve `get_adapter(pos.protocol)` to reach the four protocol-specific
seams; the rest of the engine stays protocol-agnostic.

Defaults preserve current Aave-only behavior: SUPPORTED_PROTOCOLS=["aave"], contract
falls back to CONTRACT_ADDRESS, no operator isolation (shared pool).
"""

from __future__ import annotations

import config
from core.adapters.base import ProtocolAdapter

# name → adapter instance
_ADAPTERS: dict[str, ProtocolAdapter] = {}

# Factory table — extend as protocols land (Phase B/C/E).
_FACTORIES: dict[str, type] = {}


def _load_factories() -> None:
    """Register known adapter classes lazily (avoids import cost / cycles at module load)."""
    if _FACTORIES:
        return
    from core.adapters.aave_adapter import AaveAdapter
    _FACTORIES["aave"] = AaveAdapter
    # Phase B (2026-06-17): Compound v3 (Comet). Registered but only built when
    # "compound" is in config.SUPPORTED_PROTOCOLS — Aave-only default is unchanged.
    from core.adapters.compound_adapter import CompoundAdapter
    _FACTORIES["compound"] = CompoundAdapter
    # Phase C (2026-07-20): Morpho Blue (per-market oracle). Registered but only built
    # when "morpho" is in config.SUPPORTED_PROTOCOLS — the ["aave","compound"] default
    # is unchanged (the class is a scaffold until S1–S5 fill the four seams).
    from core.adapters.morpho_adapter import MorphoAdapter
    _FACTORIES["morpho"] = MorphoAdapter
    # Phase E:
    #   _FACTORIES["fluid"]    = FluidAdapter


def _contract_for(name: str) -> str:
    """Per-protocol FlashLiquidator address, falling back to the active CONTRACT_ADDRESS."""
    return (getattr(config, "PROTOCOL_CONTRACTS", {}) or {}).get(name) or config.CONTRACT_ADDRESS


def init_adapters() -> None:
    """Build + register an adapter for each entry in config.SUPPORTED_PROTOCOLS, then
    bind each protocol's dedicated operator wallets. Idempotent. Safe no-op if a
    protocol has no factory."""
    _load_factories()
    for name in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"]):
        if name in _ADAPTERS:
            continue
        factory = _FACTORIES.get(name)
        if factory is None:
            print(f"[ADAPTERS] no factory for protocol '{name}' — skipped")
            continue
        _ADAPTERS[name] = factory(contract_address=_contract_for(name))
        print(f"[ADAPTERS] registered '{name}' → contract {_contract_for(name) or '(none)'}")
    assign_operators()


def assign_operators() -> None:
    """Bind each protocol's DEDICATED operator wallets from config.PROTOCOL_OPERATOR_KEYS
    (protocol → list of private keys). Builds one LocalAccount per key and hands them to
    the adapter. Per-protocol wallets keep nonce sequences independent so a new protocol's
    firing never collides with Aave's batch firing (A3 wires the hot path to fire each
    protocol from adapter.operators). A protocol with no keys gets operators=[] — it
    simply does not fire until wallets are provisioned in .env."""
    from eth_account import Account
    mapping = getattr(config, "PROTOCOL_OPERATOR_KEYS", {}) or {}

    # The global shared-execution_state primary (sniper lane 0). The protocol whose
    # wallet set includes it (Aave) keeps it as primary; all its OTHER wallets are
    # op_pool lanes. Other protocols have no shared primary → all wallets are op_pool.
    _primary_addr = ""
    if getattr(config, "PRIVATE_KEY", ""):
        try:
            _primary_addr = Account.from_key(config.PRIVATE_KEY).address
        except Exception:
            _primary_addr = ""

    for name, adapter in _ADAPTERS.items():
        accts = []
        for k in (mapping.get(name) or []):
            try:
                accts.append(Account.from_key(k))
            except Exception as e:
                print(f"[ADAPTERS] '{name}' skipped bad operator key: {e}")
        adapter.set_operators(accts)
        _primary = next((a for a in accts if a.address == _primary_addr), None)
        adapter.set_primary_account(_primary)
        _pool = adapter.pool_operators
        print(f"[ADAPTERS] '{name}' wallets={len(accts)} "
              f"primary={_primary.address if _primary else '—'} "
              f"pool_lanes={[a.address for a in _pool]}")


def get_adapter(name: str) -> ProtocolAdapter:
    """Resolve adapter by protocol name. Defaults to 'aave' for legacy/empty names so
    pre-existing positions (no explicit protocol) keep working. Lazily bootstraps the
    registry if a hot-path caller resolves before main.py's init_adapters() ran."""
    if not _ADAPTERS:
        init_adapters()
    return _ADAPTERS.get(name or "aave") or _ADAPTERS["aave"]


def get_adapter_for(pos) -> ProtocolAdapter:
    return get_adapter(getattr(pos, "protocol", "aave"))


def enabled_adapters() -> list[ProtocolAdapter]:
    return list(_ADAPTERS.values())


def is_registered(name: str) -> bool:
    return name in _ADAPTERS
