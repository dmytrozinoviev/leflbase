"""
Profit Router — выбирает оптимальный swap-маршрут для ликвидации.

Для каждой пары (collateral, debt) перебирает доступные маршруты и выбирает
тот, который даёт максимальный net output после fee + slippage.

Маршруты оцениваются без RPC-вызовов — только по fee_rate + модели slippage.
Latency: < 1 ms.

Routes tested:
  Route A: config baseline (из MULTI_HOP_PATHS или UNISWAP_FEE_TIERS) — всегда валиден
  Route B: multi-hop via WETH — если config прямой, а оба WETH-leg fee известны
  Route C: direct route — если config multi-hop, а прямой пул есть в UNISWAP_FEE_TIERS
"""

from eth_abi.packed import encode_packed

from config import (
    UNISWAP_FEE_TIERS,
    WETH_ADDRESS,
    estimate_slippage_rate,
    get_swap_path_info,
)


def _encode_path(
    collateral_asset: str,
    debt_asset: str,
    fee1: int,
    intermediate: str | None = None,
    fee2: int | None = None,
    intermediate2: str | None = None,
    fee3: int | None = None,
) -> bytes:
    """ABI-encode Uniswap V3 exactInput swap path (1-hop, 2-hop, or 3-hop)."""
    if intermediate2 and fee3:
        return encode_packed(
            ["address", "uint24", "address", "uint24", "address", "uint24", "address"],
            [collateral_asset, fee1, intermediate, fee2, intermediate2, fee3, debt_asset],
        )
    if intermediate:
        return encode_packed(
            ["address", "uint24", "address", "uint24", "address"],
            [collateral_asset, fee1, intermediate, fee2, debt_asset],
        )
    return encode_packed(
        ["address", "uint24", "address"],
        [collateral_asset, fee1, debt_asset],
    )


def _net_output(
    collateral_usd: float,
    fee_rate: float,
    collateral_symbol: str | None = None,
    debt_symbol: str | None = None,
) -> float:
    """Estimated net USD output after swap fee + slippage (no RPC)."""
    slippage = estimate_slippage_rate(collateral_usd, collateral_symbol, debt_symbol)
    return collateral_usd * (1 - fee_rate) * (1 - slippage)


def _weth_leg_fee(from_symbol: str, to_symbol: str) -> int | None:
    """Return known fee tier for a pair that includes WETH, or None."""
    return (
        UNISWAP_FEE_TIERS.get((from_symbol, to_symbol))
        or UNISWAP_FEE_TIERS.get((to_symbol, from_symbol))
    )


def select_best_route(
    collateral_asset: str,
    collateral_symbol: str,
    debt_asset: str,
    debt_symbol: str,
    collateral_received_usd: float,
) -> dict:
    """
    Выбирает маршрут с максимальным net output для ликвидационной пары.

    Returns:
        swap_path       — ABI-encoded Uniswap V3 path (bytes)
        fee_rate        — effective total fee fraction (e.g. 0.003)
        route_type      — "direct" | "multihop_weth"
        net_output_usd  — estimated net USD after fee + slippage
        improved        — True if a better route than config baseline was found
        base_fee_rate   — fee_rate of the config baseline route (for profit delta)
    """
    candidates = []

    # ── Route A: config baseline ──────────────────────────────────────────────
    # get_swap_path_info() prefers a real TRIPLE_HOP_PATHS/MULTI_HOP_PATHS/
    # UNISWAP_FEE_TIERS entry, but for a pair with none of those it silently returns a
    # fee=3000 PHANTOM direct pool instead of signalling "no route" (Phase 5 §5.7). This
    # function does not gate on that — callers must check config.has_verified_swap_route()
    # (or rely on the caller-side pool_too_shallow/profit gate) before trusting the result.
    base = get_swap_path_info(collateral_symbol, debt_symbol)
    if base.get("triplehop"):
        path_a = _encode_path(
            collateral_asset, debt_asset,
            base["fee1"], base["intermediate"], base["fee2"],
            base["intermediate2"], base["fee3"],
        )
    elif base["multihop"]:
        path_a = _encode_path(
            collateral_asset, debt_asset,
            base["fee1"], base["intermediate"], base["fee2"],
        )
    else:
        path_a = _encode_path(collateral_asset, debt_asset, base["fee1"])

    candidates.append({
        "swap_path":      path_a,
        "fee_rate":       base["fee_rate"],
        "route_type":     "multihop_weth" if base["multihop"] else "direct",
        "net_output_usd": _net_output(collateral_received_usd, base["fee_rate"], collateral_symbol, debt_symbol),
        "is_baseline":    True,
    })

    # ── Route B: multi-hop via WETH ───────────────────────────────────────────
    # Only if: config is direct, neither token is WETH, both WETH-legs are known.
    if not base["multihop"] and collateral_symbol != "WETH" and debt_symbol != "WETH":
        fee_to_weth   = _weth_leg_fee(collateral_symbol, "WETH")
        fee_from_weth = _weth_leg_fee("WETH", debt_symbol)
        if fee_to_weth and fee_from_weth:
            mh_rate = (fee_to_weth + fee_from_weth) / 1_000_000
            path_b  = _encode_path(
                collateral_asset, debt_asset,
                fee_to_weth, WETH_ADDRESS, fee_from_weth,
            )
            candidates.append({
                "swap_path":      path_b,
                "fee_rate":       mh_rate,
                "route_type":     "multihop_weth",
                "net_output_usd": _net_output(collateral_received_usd, mh_rate, collateral_symbol, debt_symbol),
                "is_baseline":    False,
            })

    # ── Route C: direct route ─────────────────────────────────────────────────
    # Only if: config is multi-hop AND a direct pool exists in UNISWAP_FEE_TIERS.
    # (Rare in current config, but covers future pairs.)
    if base["multihop"]:
        direct_fee = (
            UNISWAP_FEE_TIERS.get((collateral_symbol, debt_symbol))
            or UNISWAP_FEE_TIERS.get((debt_symbol, collateral_symbol))
        )
        if direct_fee:
            d_rate = direct_fee / 1_000_000
            path_c = _encode_path(collateral_asset, debt_asset, direct_fee)
            candidates.append({
                "swap_path":      path_c,
                "fee_rate":       d_rate,
                "route_type":     "direct",
                "net_output_usd": _net_output(collateral_received_usd, d_rate, collateral_symbol, debt_symbol),
                "is_baseline":    False,
            })

    # ── Select best ───────────────────────────────────────────────────────────
    best = max(candidates, key=lambda r: r["net_output_usd"])

    return {
        "swap_path":      best["swap_path"],
        "fee_rate":       best["fee_rate"],
        "route_type":     best["route_type"],
        "net_output_usd": best["net_output_usd"],
        "improved":       not best["is_baseline"],
        "base_fee_rate":  base["fee_rate"],
    }
