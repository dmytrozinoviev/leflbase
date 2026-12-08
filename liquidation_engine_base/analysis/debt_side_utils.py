from cache.price_cache import get_price


# Correlated pairs: collateral and debt track the same underlying asset.
# For these pairs debt-side liquidation via "debt price rises" is not a valid
# standalone trigger because collateral tends to move together with the debt leg.
CORRELATED_DEBT_SIDE: set[tuple[str, str]] = {
    ("weETH", "WETH"),
    ("wstETH", "WETH"),
    ("rETH", "WETH"),
    ("tBTC", "WBTC"),
    # BUG-89 (2026-05-19): WETH/WBTC added so STALE_BLOCK bypasses to oracle-ratio gate.
    # liq_price for this pair changes when WBTC price moves — stale liq_price guard is
    # too strict when breakdown multicall fails (b'\x00' RPC degradation).
    # The oracle-ratio gate (WETH/WBTC ratio vs corr_ratio_liq) is the correct safety net.
    # Anchor = WBTC (debt_symbol). Implies: no separate debt-side position for WBTC-rising trigger.
    ("WETH", "WBTC"),
    # 2026-05-27: reverse-orientation correlated pairs (base collateral / LST debt).
    # Position liquidates as the LST debt appreciates vs WETH/WBTC (staking yield + accrual).
    # The collateral-side USD gate is INVALID here — when WETH/USD drops the LST debt drops
    # too, so the USD HF falsely flips liquidatable → not_liquidatable revert (0xB1e1 WETH/wstETH,
    # 2026-05-27). The ratio gate (anchor = debt_symbol = the LST) is the correct trigger.
    ("WETH", "wstETH"),
    ("WETH", "weETH"),
    ("WETH", "rETH"),
    ("WBTC", "tBTC"),
    # Cross-LST pairs: both legs track WETH, so USD HF is invalid when WETH moves.
    # Must use ratio gate (Gate 11) — liq_price in USD fluctuates with WETH while
    # the actual collateral/debt ratio is stable → USD-based Gate 12 fires false
    # positives on every WETH drop (not_liquidatable reverts 2026-06-09).
    ("weETH", "wstETH"),
    ("rETH",  "wstETH"),
    ("weETH", "rETH"),
    ("rETH",  "weETH"),
}


def is_correlated_debt_pair(collateral_symbol: str, debt_symbol: str) -> bool:
    return (collateral_symbol or "", debt_symbol or "") in CORRELATED_DEBT_SIDE


def compute_debt_hf(position, debt_price: float) -> float:
    """HF proxy for debt-side positions: threshold_price / current_debt_price."""
    if not position or getattr(position, "debt_liq_price", 0.0) <= 0 or debt_price <= 0:
        return 0.0
    return position.debt_liq_price / debt_price


def get_live_debt_usd(position) -> float:
    """
    Return current debt USD notional.

    For volatile debt legs we prefer token_amount × live_price. This keeps
    debt-side profit sizing current between position refreshes. Falls back to the
    cached USD debt when raw token amount is unavailable.
    """
    if not position:
        return 0.0

    token_amount = float(getattr(position, "debt_token_amount", 0.0) or 0.0)
    if token_amount <= 0:
        return float(getattr(position, "debt_amount", 0.0) or 0.0)

    debt_symbol = getattr(position, "debt_symbol", "")
    if debt_symbol in {"USDC", "USDC.e", "USDT", "DAI"}:
        price = 1.0
    else:
        price = get_price(debt_symbol) or float(getattr(position, "debt_price_at_breakdown", 0.0) or 0.0)

    if price <= 0:
        return float(getattr(position, "debt_amount", 0.0) or 0.0)
    return token_amount * price


def get_debt_trigger_price(position) -> float:
    trigger = float(getattr(position, "pre_debt_trigger_price", 0.0) or 0.0)
    if trigger > 0:
        return trigger
    return float(getattr(position, "debt_liq_price", 0.0) or 0.0)


def debt_distance_pct(position, current_debt_price: float) -> float:
    """
    Positive means "price still needs to rise by X% to reach debt_liq_price".
    Negative means the debt-side threshold has already been crossed.
    """
    if not position or getattr(position, "debt_liq_price", 0.0) <= 0 or current_debt_price <= 0:
        return 0.0
    return (position.debt_liq_price / current_debt_price - 1.0) * 100.0
