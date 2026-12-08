"""
Pre-encode liquidate() / liquidateMany() calldata at decision time (pure Python, no RPC).

At execution time only nonce fetch + sign + send remain — saving the
build_transaction() ABI encoding step (~10–50 ms in hot path).
"""

from eth_abi import encode
from web3 import Web3

# 4-byte selector: keccak256("liquidate(address,address,address,uint256,bytes,uint256,uint256)")
# Phase 7 (2026-08-12): bool payKairos removed — no Kairos Express Lane equivalent on Base.
LIQUIDATE_SELECTOR: bytes = Web3.keccak(
    text="liquidate(address,address,address,uint256,bytes,uint256,uint256)"
)[:4]

# v15: keccak256("liquidateBalancerDebt(address,address,address,uint256,bytes,uint256,uint256)")
# Phase 7 (2026-08-12): bool payKairos removed.
LIQUIDATE_BALANCER_DEBT_SELECTOR: bytes = Web3.keccak(
    text="liquidateBalancerDebt(address,address,address,uint256,bytes,uint256,uint256)"
)[:4]

# 4-byte selector: keccak256("liquidateMany(address[],address[],address,uint256[],bytes[],uint256,uint256)")
# Phase 7 (2026-08-12): bool payKairos removed.
LIQUIDATE_MANY_SELECTOR: bytes = Web3.keccak(
    text="liquidateMany(address[],address[],address,uint256[],bytes[],uint256,uint256)"
)[:4]

# Phase 7 (2026-08-12): keccak256("liquidateManyBalancer(address[],address[],address,uint256[],bytes[],uint256,uint256)")
# v19 added liquidateManyBalancer; v20 briefly added bool payKairos, removed again Phase 7.
LIQUIDATE_MANY_BALANCER_SELECTOR: bytes = Web3.keccak(
    text="liquidateManyBalancer(address[],address[],address,uint256[],bytes[],uint256,uint256)"
)[:4]

_TYPES = ["address", "address", "address", "uint256", "bytes", "uint256", "uint256"]
_MANY_TYPES = ["address[]", "address[]", "address", "uint256[]", "bytes[]", "uint256", "uint256"]


def encode_liquidate(
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidate().
    deadline=0 → no on-chain expiry check (default). Pass int(time.time())+30 for stale-TX protection.
    """
    return LIQUIDATE_SELECTOR + encode(
        _TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            swap_path,
            min_profit_wei,
            deadline,
        ],
    )


def encode_liquidate_balancer_debt(
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateBalancerDebt() (v15, 0% fee)."""
    return LIQUIDATE_BALANCER_DEBT_SELECTOR + encode(
        _TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            swap_path,
            min_profit_wei,
            deadline,
        ],
    )


def encode_liquidate_many(
    borrowers: list[str],
    collateral_assets: list[str],
    debt_asset: str,
    debt_amounts: list[int],
    swap_paths: list[bytes],
    total_min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateMany() (Aave 0.09% FL)."""
    return LIQUIDATE_MANY_SELECTOR + encode(
        _MANY_TYPES,
        [
            [Web3.to_checksum_address(b) for b in borrowers],
            [Web3.to_checksum_address(c) for c in collateral_assets],
            Web3.to_checksum_address(debt_asset),
            debt_amounts,
            swap_paths,
            total_min_profit_wei,
            deadline,
        ],
    )


def encode_liquidate_many_balancer(
    borrowers: list[str],
    collateral_assets: list[str],
    debt_asset: str,
    debt_amounts: list[int],
    swap_paths: list[bytes],
    total_min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateManyBalancer() (Balancer 0% FL, v19 OP=15)."""
    return LIQUIDATE_MANY_BALANCER_SELECTOR + encode(
        _MANY_TYPES,
        [
            [Web3.to_checksum_address(b) for b in borrowers],
            [Web3.to_checksum_address(c) for c in collateral_assets],
            Web3.to_checksum_address(debt_asset),
            debt_amounts,
            swap_paths,
            total_min_profit_wei,
            deadline,
        ],
    )


# FLP v2 (2026-05-21, BUG-C8): liquidateCompound — added uint256 minCollateral
LIQUIDATE_COMPOUND_SELECTOR: bytes = Web3.keccak(
    text="liquidateCompound(address,address,address,address,uint256,bytes,uint256,uint256,uint256)"
)[:4]

_COMPOUND_TYPES = ["address", "address", "address", "address", "uint256", "bytes", "uint256", "uint256", "uint256"]


def encode_liquidate_compound(
    comet: str,
    base_token: str,
    borrower: str,
    collateral_asset: str,
    flash_amount_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
    min_collateral_wei: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidatorProtocol.liquidateCompound().
    v2: min_collateral_wei = per-call slippage guard for IComet.buyCollateral.
    Pass 0 for permissive (legacy v1 behaviour), recommended: 95% of expected collateral.
    """
    return LIQUIDATE_COMPOUND_SELECTOR + encode(
        _COMPOUND_TYPES,
        [
            Web3.to_checksum_address(comet),
            Web3.to_checksum_address(base_token),
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            flash_amount_wei,
            swap_path,
            min_profit_wei,
            deadline,
            min_collateral_wei,
        ],
    )


# FLP v2 (2026-05-21, BUG-C8): liquidateCompoundMulti — added uint256[] minCollaterals
LIQUIDATE_COMPOUND_MULTI_SELECTOR: bytes = Web3.keccak(
    text="liquidateCompoundMulti(address,address,address,address[],uint256[],bytes[],uint256,uint256,uint256,uint256[])"
)[:4]

_COMPOUND_MULTI_TYPES = [
    "address",     # comet
    "address",     # baseToken
    "address",     # borrower
    "address[]",   # collateralAssets
    "uint256[]",   # flashAmounts
    "bytes[]",     # swapPaths
    "uint256",     # flashAmount (= sum(flashAmounts))
    "uint256",     # minProfitWei
    "uint256",     # deadline
    "uint256[]",   # minCollaterals — per-asset slippage guards (v2)
]


def encode_liquidate_compound_multi(
    comet: str,
    base_token: str,
    borrower: str,
    collateral_assets: list,   # list[str]
    flash_amounts: list,       # list[int]
    swap_paths: list,          # list[bytes]
    flash_amount_wei: int,     # sum(flash_amounts)
    min_profit_wei: int,
    deadline: int = 0,
    min_collaterals_wei: list = None,   # list[int], length == collateral_assets (v2)
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidatorProtocol.liquidateCompoundMulti().
    v2: min_collaterals_wei[i] = per-asset slippage guard. Defaults to zeros (permissive).
    """
    n = len(collateral_assets)
    if not (1 <= n <= 5):
        raise ValueError(f"compound multi: need 1..5 collaterals, got {n}")
    if not (len(flash_amounts) == n == len(swap_paths)):
        raise ValueError("compound multi: parallel array lengths must match")
    if sum(flash_amounts) != flash_amount_wei:
        raise ValueError(
            f"compound multi: sum(flash_amounts)={sum(flash_amounts)} != "
            f"flash_amount_wei={flash_amount_wei}"
        )
    if min_collaterals_wei is None:
        min_collaterals_wei = [0] * n
    if len(min_collaterals_wei) != n:
        raise ValueError(
            f"compound multi: min_collaterals_wei len={len(min_collaterals_wei)} != n={n}"
        )

    return LIQUIDATE_COMPOUND_MULTI_SELECTOR + encode(
        _COMPOUND_MULTI_TYPES,
        [
            Web3.to_checksum_address(comet),
            Web3.to_checksum_address(base_token),
            Web3.to_checksum_address(borrower),
            [Web3.to_checksum_address(a) for a in collateral_assets],
            list(flash_amounts),
            [bytes(p) for p in swap_paths],
            flash_amount_wei,
            min_profit_wei,
            deadline,
            list(min_collaterals_wei),
        ],
    )


# FLP v1: liquidateEuler(address,address,address,address,address,uint256,bytes,uint256,uint256) — deadline added
LIQUIDATE_EULER_SELECTOR: bytes = Web3.keccak(
    text="liquidateEuler(address,address,address,address,address,uint256,bytes,uint256,uint256)"
)[:4]

_EULER_TYPES = [
    "address",  # liabilityVault
    "address",  # collateralVault
    "address",  # liabilityAsset
    "address",  # collateralAsset
    "address",  # violator
    "uint256",  # repayAssets
    "bytes",    # swapPath
    "uint256",  # minProfitWei
    "uint256",  # deadline
]


def encode_liquidate_euler(
    liability_vault: str,
    collateral_vault: str,
    liability_asset: str,
    collateral_asset: str,
    violator: str,
    repay_assets_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidatorProtocol.liquidateEuler()."""
    return LIQUIDATE_EULER_SELECTOR + encode(
        _EULER_TYPES,
        [
            Web3.to_checksum_address(liability_vault),
            Web3.to_checksum_address(collateral_vault),
            Web3.to_checksum_address(liability_asset),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(violator),
            repay_assets_wei,
            swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# FLP OP=8 (Phase C / C6, 2026-07-20): liquidateMorpho — Morpho Blue.
# Signature matches contracts/src/FlashLiquidatorProtocol.sol:372 (and the battle-tested
# v2 encoder liquidation_engine_v2/protocols/morpho_adapter.py:64) EXACTLY:
#   liquidateMorpho((address,address,address,address,uint256),address,uint256,
#                   address,uint256,bytes,uint256,uint256)
# The first arg is the Morpho MarketParams STRUCT, ABI-ordered
#   (loanToken, collateralToken, oracle, irm, lltv) — a wrong field order reverts on-chain.
# 🔴 OP=8 reverts until the contract is redeployed with the correct Morpho core (plan C1/SR-C);
# this encoder is inert until then (morpho ∉ SUPPORTED_PROTOCOLS).
LIQUIDATE_MORPHO_SELECTOR: bytes = Web3.keccak(
    text="liquidateMorpho((address,address,address,address,uint256),"
         "address,uint256,address,uint256,bytes,uint256,uint256)"
)[:4]

_MORPHO_TYPES = [
    "(address,address,address,address,uint256)",  # MarketParams (loanToken,collateralToken,oracle,irm,lltv)
    "address",   # borrower
    "uint256",   # seizedAssets
    "address",   # debtAsset (= loanToken; the Aave flash-loan asset)
    "uint256",   # flashAmount
    "bytes",     # swapPath (collateralToken → debtAsset)
    "uint256",   # minProfitWei
    "uint256",   # deadline
]


def encode_liquidate_morpho(
    loan_token: str,
    collateral_token: str,
    oracle: str,
    irm: str,
    lltv_wad: int,
    borrower: str,
    seized_assets_wei: int,
    debt_asset: str,
    flash_amount_wei: int,
    swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidatorProtocol.liquidateMorpho() (OP=8).

    The MarketParams struct fields are passed individually (loan_token, collateral_token,
    oracle, irm, lltv_wad) and assembled into the ABI tuple in the on-chain field order.
    seized_assets_wei: collateral to seize (Morpho liquidate mode repaidShares=0).
    flash_amount_wei:  Aave flash of debt_asset (≥ repaidAssets Morpho will pull).
    swap_path:         UniV3 path collateralToken → debtAsset.
    """
    return LIQUIDATE_MORPHO_SELECTOR + encode(
        _MORPHO_TYPES,
        [
            (
                Web3.to_checksum_address(loan_token),
                Web3.to_checksum_address(collateral_token),
                Web3.to_checksum_address(oracle),
                Web3.to_checksum_address(irm),
                int(lltv_wad),
            ),
            Web3.to_checksum_address(borrower),
            seized_assets_wei,
            Web3.to_checksum_address(debt_asset),
            flash_amount_wei,
            swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# v4 (fixplan B3в, 2026-08-14) ── Morpho Blue via Aerodrome SlipStream ─────────
# Same Morpho leg as OP=8, but the seized collateral is sold on Aerodrome (pools keyed by
# int24 tickSpacing) with an optional Uniswap V3 tail for the mid→loan hop. On Base every
# non-cbBTC/WETH collateral's real depth is on Aerodrome — LBTC has no Uniswap V3 pool at
# all (see config.AERODROME_LEGS for the measured numbers).
# liquidateMorphoAerodrome((address,address,address,address,uint256),address,uint256,
#                          address,uint256,address,int24,bytes,uint256,uint256)
LIQUIDATE_MORPHO_AERO_SELECTOR: bytes = Web3.keccak(
    text="liquidateMorphoAerodrome((address,address,address,address,uint256),"
         "address,uint256,address,uint256,address,int24,bytes,uint256,uint256)"
)[:4]

_MORPHO_AERO_TYPES = [
    "(address,address,address,address,uint256)",  # MarketParams
    "address",   # borrower
    "uint256",   # seizedAssets
    "address",   # debtAsset (= loanToken; the Aave flash-loan asset)
    "uint256",   # flashAmount
    "address",   # aeroTokenOut — output of the Aerodrome leg (WETH / cbBTC / loan token)
    "int24",     # aeroTickSpacing — SlipStream pool key, NOT a Uniswap fee tier
    "bytes",     # tailSwapPath — UniV3 aeroTokenOut → loanToken ("" when they are the same)
    "uint256",   # minProfitWei
    "uint256",   # deadline
]


def encode_liquidate_morpho_aerodrome(
    loan_token: str,
    collateral_token: str,
    oracle: str,
    irm: str,
    lltv_wad: int,
    borrower: str,
    seized_assets_wei: int,
    debt_asset: str,
    flash_amount_wei: int,
    aero_token_out: str,
    tick_spacing: int,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidatorProtocol.liquidateMorphoAerodrome()."""
    return LIQUIDATE_MORPHO_AERO_SELECTOR + encode(
        _MORPHO_AERO_TYPES,
        [
            (
                Web3.to_checksum_address(loan_token),
                Web3.to_checksum_address(collateral_token),
                Web3.to_checksum_address(oracle),
                Web3.to_checksum_address(irm),
                int(lltv_wad),
            ),
            Web3.to_checksum_address(borrower),
            seized_assets_wei,
            Web3.to_checksum_address(debt_asset),
            flash_amount_wei,
            Web3.to_checksum_address(aero_token_out),
            int(tick_spacing),
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# v21 (Phase 7, 2026-08-12) ── Aerodrome SlipStream LST liquidation ────────────
# Was liquidateCamelot() (v17) — Camelot never deployed on Base, replaced with Aerodrome
# SlipStream. Signature also gained int24 aeroTickSpacing (SlipStream identifies pools
# by tickSpacing, not a per-pool-implicit fee like Algebra) and dropped bool payKairos.
# liquidateAerodrome(address,address,address,uint256,int24,bytes,uint256,uint256)
LIQUIDATE_AERODROME_SELECTOR: bytes = Web3.keccak(
    text="liquidateAerodrome(address,address,address,uint256,int24,bytes,uint256,uint256)"
)[:4]

_AERODROME_LIQ_TYPES = ["address", "address", "address", "uint256", "int24", "bytes", "uint256", "uint256"]


def encode_liquidate_aerodrome(
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    tick_spacing: int,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateAerodrome() (v21).

    tick_spacing: Aerodrome SlipStream pool tick spacing for collateral/WETH — see
    config.AERODROME_TICK_SPACING (NOT a Uniswap V3 fee tier).
    tail_swap_path: UniV3 path WETH → debt (empty bytes b"" if debt == WETH).
    """
    return LIQUIDATE_AERODROME_SELECTOR + encode(
        _AERODROME_LIQ_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            tick_spacing,
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# v17 ── Fluid DEX LST liquidation ─────────────────────────────────────────────
# liquidateFluid(address,address,address,uint256,address,bytes,uint256,uint256)
# Phase 7 (2026-08-12): bool payKairos removed.
LIQUIDATE_FLUID_SELECTOR: bytes = Web3.keccak(
    text="liquidateFluid(address,address,address,uint256,address,bytes,uint256,uint256)"
)[:4]

_FLUID_LIQ_TYPES = ["address", "address", "address", "uint256", "address", "bytes", "uint256", "uint256"]


def encode_liquidate_fluid(
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    fluid_pool: str,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateFluid() (v17).

    fluid_pool: Fluid DEX pool address (weETH/ETH or wstETH/ETH).
    tail_swap_path: UniV3 path WETH → debt (empty bytes b"" if debt == WETH).
    """
    return LIQUIDATE_FLUID_SELECTOR + encode(
        _FLUID_LIQ_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            Web3.to_checksum_address(fluid_pool),
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# v17 ── Split routing LST liquidation (B-12) ──────────────────────────────────
# Was Camelot+Fluid split, now Aerodrome+Fluid split (Phase 7, 2026-08-12) — gained
# int24 aeroTickSpacing, dropped bool payKairos.
# liquidateSplit(address,address,address,uint256,address,uint256,int24,bytes,uint256,uint256)
LIQUIDATE_SPLIT_SELECTOR: bytes = Web3.keccak(
    text="liquidateSplit(address,address,address,uint256,address,uint256,int24,bytes,uint256,uint256)"
)[:4]

_SPLIT_LIQ_TYPES = ["address", "address", "address", "uint256", "address", "uint256", "int24", "bytes", "uint256", "uint256"]


def encode_liquidate_split(
    borrower: str,
    collateral_asset: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    fluid_pool: str,
    aero_amount_wei: int,
    tick_spacing: int,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Return ABI-encoded calldata for FlashLiquidator.liquidateSplit() (v17 B-12).

    aero_amount_wei: how much collateral (in token units) goes to Aerodrome; rest goes to Fluid.
    tick_spacing: Aerodrome SlipStream pool tick spacing for collateral/WETH.
    fluid_pool: Fluid DEX pool address for the LST token.
    tail_swap_path: UniV3 path WETH → debt (empty bytes b"" if debt == WETH).
    """
    return LIQUIDATE_SPLIT_SELECTOR + encode(
        _SPLIT_LIQ_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            Web3.to_checksum_address(fluid_pool),
            aero_amount_wei,
            tick_spacing,
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# v18 ── aToken fallback liquidations ─────────────────────────────────────────
# Used when Aave has frozen the LST market. receiveAToken=true always works.
# After liquidation the contract holds an aToken; POOL.withdraw() redeems it.

# liquidateAerodromeAtoken(address,address,address,address,uint256,int24,bytes,uint256,uint256)
# Was liquidateCamelotAtoken (v18); Phase 7 (2026-08-12): Camelot→Aerodrome, gained
# int24 aeroTickSpacing, dropped bool payKairos.
LIQUIDATE_AERODROME_ATOKEN_SELECTOR: bytes = Web3.keccak(
    text="liquidateAerodromeAtoken(address,address,address,address,uint256,int24,bytes,uint256,uint256)"
)[:4]

_AERODROME_ATOKEN_TYPES = ["address", "address", "address", "address", "uint256", "int24", "bytes", "uint256", "uint256"]


def encode_liquidate_aerodrome_atoken(
    borrower: str,
    collateral_asset: str,
    atoken_address: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    tick_spacing: int,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Calldata for liquidateAerodromeAtoken() — frozen-market fallback (v18)."""
    return LIQUIDATE_AERODROME_ATOKEN_SELECTOR + encode(
        _AERODROME_ATOKEN_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(atoken_address),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            tick_spacing,
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# liquidateFluidAtoken(address,address,address,address,uint256,address,bytes,uint256,uint256)
# Phase 7 (2026-08-12): bool payKairos removed.
LIQUIDATE_FLUID_ATOKEN_SELECTOR: bytes = Web3.keccak(
    text="liquidateFluidAtoken(address,address,address,address,uint256,address,bytes,uint256,uint256)"
)[:4]

_FLUID_ATOKEN_TYPES = ["address", "address", "address", "address", "uint256", "address", "bytes", "uint256", "uint256"]


def encode_liquidate_fluid_atoken(
    borrower: str,
    collateral_asset: str,
    atoken_address: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    fluid_pool: str,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Calldata for liquidateFluidAtoken() — frozen-market fallback (v18)."""
    return LIQUIDATE_FLUID_ATOKEN_SELECTOR + encode(
        _FLUID_ATOKEN_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(atoken_address),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            Web3.to_checksum_address(fluid_pool),
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# liquidateSplitAtoken(address,address,address,address,uint256,address,uint256,int24,bytes,uint256,uint256)
# Phase 7 (2026-08-12): Camelot→Aerodrome, gained int24 aeroTickSpacing, dropped bool payKairos.
LIQUIDATE_SPLIT_ATOKEN_SELECTOR: bytes = Web3.keccak(
    text="liquidateSplitAtoken(address,address,address,address,uint256,address,uint256,int24,bytes,uint256,uint256)"
)[:4]

_SPLIT_ATOKEN_TYPES = ["address", "address", "address", "address", "uint256", "address", "uint256", "int24", "bytes", "uint256", "uint256"]


def encode_liquidate_split_atoken(
    borrower: str,
    collateral_asset: str,
    atoken_address: str,
    debt_asset: str,
    debt_to_cover_wei: int,
    fluid_pool: str,
    aero_amount_wei: int,
    tick_spacing: int,
    tail_swap_path: bytes,
    min_profit_wei: int,
    deadline: int = 0,
) -> bytes:
    """Calldata for liquidateSplitAtoken() — frozen-market fallback (v18)."""
    return LIQUIDATE_SPLIT_ATOKEN_SELECTOR + encode(
        _SPLIT_ATOKEN_TYPES,
        [
            Web3.to_checksum_address(borrower),
            Web3.to_checksum_address(collateral_asset),
            Web3.to_checksum_address(atoken_address),
            Web3.to_checksum_address(debt_asset),
            debt_to_cover_wei,
            Web3.to_checksum_address(fluid_pool),
            aero_amount_wei,
            tick_spacing,
            tail_swap_path,
            min_profit_wei,
            deadline,
        ],
    )


# NOTE (Phase 7, 2026-08-12): encode_liquidate_camelot_residual() removed — it encoded
# calldata for liquidateCamelotResidual(), a Solidity function that was already absent
# from the deployed contract since v19 (FIX-VENUE-RESIDUAL, 2026-06-11; confirmed absent
# again in the v21 Aerodrome rewrite). The encoder itself was dead code with zero callers
# (workers/decision_worker.py has carried a comment about this since 2026-06-11).

# ── UniV3 path encoding helper (for tail paths in Aerodrome/Fluid routing) ────

def encode_uniswap_path(token_addresses: list[str], fees: list[int]) -> bytes:
    """Encode a UniV3 exactInput path as packed bytes: addr0 + fee0 + addr1 [+ fee1 + addr2 ...].

    token_addresses: list of checksum addresses in swap order
    fees: list of fee tiers (len = len(token_addresses) - 1)

    Example: encode_uniswap_path([WETH, USDC], [500]) → WETH(20b) + 500(3b) + USDC(20b)
    """
    assert len(fees) == len(token_addresses) - 1, "fees must have one fewer element than tokens"
    result = bytes.fromhex(token_addresses[0][2:].lower())
    for fee, addr in zip(fees, token_addresses[1:]):
        result += fee.to_bytes(3, "big")
        result += bytes.fromhex(addr[2:].lower())
    return result


# ── B5 (2026-09-28): MorphoLiquidatorV5 — Morpho callback, no flash loan ─────────────
# liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,
#           (uint256,(uint8,address,address,bytes)[])[])
# A separate contract (contracts/src/MorphoLiquidatorV5.sol), not an OP of
# FlashLiquidatorProtocol: the seized collateral is sold inside onMorphoLiquidate along `legs`,
# each leg a chain of hops straight into UniV3-style pools (any SlipStream factory, Uniswap V3,
# PancakeSwap V3) or an owner-whitelisted aggregator call. Fork-proven on the 15.09 cascade.
V5_HOP_V3_POOL = 0
V5_HOP_AGGREGATOR = 1

_MORPHO_V5_TYPES = [
    "(address,address,address,address,uint256)",   # MarketParams
    "address",                                      # borrower
    "uint256",                                      # seizedAssets
    "uint256",                                      # repaidShares
    "uint256",                                      # minProfit (loan-token raw)
    "uint256",                                      # deadline (0 = none)
    "(uint256,(uint8,address,address,bytes)[])[]",  # legs: (amountIn, hops[(kind,target,tokenOut,data)])
]

LIQUIDATE_MORPHO_V5_SELECTOR: bytes = Web3.keccak(
    text="liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,"
         "(uint256,(uint8,address,address,bytes)[])[])"
)[:4]


def encode_liquidate_morpho_v5(
    loan_token: str,
    collateral_token: str,
    oracle: str,
    irm: str,
    lltv_wad: int,
    borrower: str,
    legs: list,
    seized_assets_wei: int = 0,
    repaid_shares: int = 0,
    min_profit_wei: int = 0,
    deadline: int = 0,
) -> bytes:
    """ABI calldata for MorphoLiquidatorV5.liquidate().

    `legs` = [(amount_in, [(kind, target, token_out, data), ...]), ...]. amount_in is the
    collateral fed into the leg's first hop; 0 = whatever is still unsold (put it on the last
    leg). Every leg must end in `loan_token` (the contract reverts BadHop otherwise).
    Exactly one of seized_assets_wei / repaid_shares must be non-zero (Morpho's own rule)."""
    if (seized_assets_wei > 0) == (repaid_shares > 0):
        raise ValueError("morpho v5: exactly one of seized_assets_wei / repaid_shares must be > 0")
    if not legs:
        raise ValueError("morpho v5: no legs")
    enc_legs = []
    for amount_in, hops in legs:
        if not hops:
            raise ValueError("morpho v5: empty leg")
        if Web3.to_checksum_address(hops[-1][2]) != Web3.to_checksum_address(loan_token):
            raise ValueError("morpho v5: leg does not end in the loan token")
        enc_legs.append((
            int(amount_in),
            [(int(k), Web3.to_checksum_address(t), Web3.to_checksum_address(o), bytes(d))
             for k, t, o, d in hops],
        ))
    return LIQUIDATE_MORPHO_V5_SELECTOR + encode(
        _MORPHO_V5_TYPES,
        [
            (
                Web3.to_checksum_address(loan_token),
                Web3.to_checksum_address(collateral_token),
                Web3.to_checksum_address(oracle),
                Web3.to_checksum_address(irm),
                int(lltv_wad),
            ),
            Web3.to_checksum_address(borrower),
            int(seized_assets_wei),
            int(repaid_shares),
            int(min_profit_wei),
            int(deadline),
            enc_legs,
        ],
    )
