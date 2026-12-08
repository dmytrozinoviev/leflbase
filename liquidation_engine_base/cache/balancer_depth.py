"""Balancer Vault depth cache (FIX-5, 2026-05-23).

Periodic balanceOf(BALANCER_VAULT) for each debt token used in liquidateBalancerDebt().
Allows profit_simulator to fall back to Aave FL when Balancer pool is drained.

Root cause: PROLIV 2026-05-22 19:31:18 — $418.68 WETH/USDC liquidation reverted
BAL#528 because Balancer USDC pool was drained by competing bots during cascade.
Without depth pre-check, every BAL#528 burns gas + still requires Aave FL retry.

Updated by: aave_utilization_monitor (extended in FIX-5 to also poll Balancer Vault).
Read by:    analysis.profit_simulator._use_balancer gate.
"""
import threading
import time

_lock = threading.Lock()
_balances_usd: dict[str, float] = {}     # debt_sym -> USD balance
_updated_at: dict[str, float] = {}       # debt_sym -> timestamp
_MAX_AGE_SEC: float = 60.0               # treat older entries as unknown


def update_balance(debt_symbol: str, balance_usd: float) -> None:
    """Update cached Balancer Vault USD balance for a debt token."""
    with _lock:
        _balances_usd[debt_symbol] = balance_usd
        _updated_at[debt_symbol] = time.time()
    try:
        from cache.boundary_stats import bump as _bstats_bump
        _bstats_bump("balancer_write")
    except Exception:
        pass


def get_balance(debt_symbol: str) -> float | None:
    """Return cached USD balance or None if stale/missing."""
    with _lock:
        ts = _updated_at.get(debt_symbol, 0.0)
        if ts == 0.0 or time.time() - ts > _MAX_AGE_SEC:
            return None
        return _balances_usd.get(debt_symbol)


def has_sufficient(debt_symbol: str, needed_usd: float, safety_margin: float = 0.90) -> bool:
    """True if Balancer Vault has enough debt token to cover `needed_usd` with safety margin.

    Returns False if cache is empty/stale (fail-safe: route to Aave FL).
    """
    bal = get_balance(debt_symbol)
    if bal is None:
        return False
    return bal * safety_margin >= needed_usd


def snapshot() -> dict[str, tuple[float, float]]:
    """Return {debt_sym: (balance_usd, age_sec)} for diagnostics."""
    now = time.time()
    with _lock:
        return {
            sym: (bal, now - _updated_at.get(sym, now))
            for sym, bal in _balances_usd.items()
        }
