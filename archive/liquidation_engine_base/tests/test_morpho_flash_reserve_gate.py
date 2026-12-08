"""Readiness №8 (fixplan 2026-08-14) — во флеш берём только резервы Aave v3 Base.

Флеш-нога ликвидации — `POOL.flashLoanSimple(this, loanToken, …)`, то есть loan-токен рынка
ОБЯЗАН быть резервом Aave Base. Гейт проверял «токен известен движку»
(COLLATERAL_WHITELIST ∪ DEBT_TOKENS ∪ STABLECOINS), а эти множества шире резервов
НАМЕРЕННО: Morpho пермиссионлесс, и туда добавлены USDT/DAI/USDe/cbXRP/SOL, которых Aave
на Base не листит. Сегодня безопасно только потому, что весь объём Base Morpho занят в USDC
(blue-api, 2026-08-14) — но рынок с loan=USDT может появиться в любой день, и это revert на
flashLoanSimple со сожжённым газом.

Список резервов снят on-chain 2026-08-14: Pool.getReservesList() = 15 адресов, у всех
FLASHLOAN_ENABLED (бит 63) = 1.
"""

from __future__ import annotations

import pytest

import config
from core.adapters.morpho_adapter import MorphoAdapter

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDT = "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"     # реальный токен Base, НЕ резерв Aave
CONTRACT = "0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE"
BORROWER = "0x1111111111111111111111111111111111111111"


def _adapter() -> MorphoAdapter:
    return MorphoAdapter(contract_address=CONTRACT)


# ── справочник резервов ──────────────────────────────────────────────────────────

def test_reserve_table_matches_the_onchain_snapshot():
    """15 резервов, снятых с Pool.getReservesList() 2026-08-14."""
    assert len(config.AAVE_BASE_FLASH_RESERVES) == 15
    assert config.FLASH_RESERVE_SYMBOLS == {
        "WETH", "cbETH", "USDbC", "wstETH", "USDC", "weETH", "cbBTC", "ezETH",
        "GHO", "wrsETH", "LBTC", "EURC", "AAVE", "tBTC", "syrupUSDC",
    }


@pytest.mark.parametrize("token", ["USDC", "WETH", "cbBTC", USDC.lower(), WETH])
def test_reserves_are_flash_loanable(token):
    assert config.is_flash_loanable(token) is True


@pytest.mark.parametrize("token", ["USDT", "DAI", "USDe", "cbXRP", "SOL", USDT, "", None])
def test_non_reserves_are_not(token):
    """USDT/DAI лежат в STABLECOINS осознанно (Morpho-токены) — но флеш по ним невозможен."""
    assert config.is_flash_loanable(token) is False


def test_the_gap_the_point_describes_is_real():
    """Пункт держится на том, что STABLECOINS ШИРЕ резервов — иначе фикса не требуется."""
    assert config.STABLECOINS - config.FLASH_RESERVE_SYMBOLS == {"USDT", "DAI"}


# ── гейт ─────────────────────────────────────────────────────────────────────────

def test_gate_rejects_a_market_whose_loan_token_aave_does_not_list():
    assert _adapter().has_swap_route("WETH", "USDT") is False


def test_gate_still_accepts_the_real_base_markets():
    assert _adapter().has_swap_route("cbBTC", "USDC") is True
    assert _adapter().has_swap_route("WETH", "USDC") is True


# ── сборка calldata: fail-CLOSED по АДРЕСУ loanToken ─────────────────────────────

def _record(loan_token: str, loan_sym: str) -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": loan_sym,
        "collateral_decimals": 18, "loan_decimals": 6,
        "market_params": {
            "loanToken": loan_token, "collateralToken": WETH,
            "oracle": "0x" + "0a" * 20, "irm": "0x" + "0b" * 20,
            "lltv_wad": 860000000000000000,
        },
        "oracle_price": 3 * 10 ** 27,
        "collateral_raw": 10 ** 18,
        "borrow_raw": 2_000 * 10 ** 6,
    }


def test_build_refuses_a_non_reserve_loan_token():
    """Даже если символ как-то прошёл гейт — сборка обязана упасть, а не отдать calldata,
    которая гарантированно ревертит на flashLoanSimple."""
    with pytest.raises(ValueError, match="Aave Base reserve"):
        _adapter().plan_liquidation(_record(USDT, "USDT"))


def test_build_works_for_a_reserve_loan_token():
    plan = _adapter().plan_liquidation(_record(USDC, "USDC"))
    assert plan["repaid"] > 0 and plan["flash_amount"] >= plan["repaid"]
