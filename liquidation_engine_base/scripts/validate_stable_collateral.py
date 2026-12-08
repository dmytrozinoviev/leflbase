#!/usr/bin/env python3
"""
Read-only валидация стейбл-залога (2026-06-15).

Реплицирует ЛОГИКУ aave_positions_fetcher (выбор best_collateral / best_debt +
debt-side liq_price) напрямую через web3, импортируя только НОВЫЙ config.
Цель: доказать, что с добавлением стейблов в COLLATERAL_WHITELIST позиция
«стейбл-залог → волатильный долг» собирается и получает корректный debt_liq_price.

НЕ трогает /opt/radar и не шлёт транзакций. Только eth_call.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web3 import Web3
import config as C

RPC = os.getenv("VALIDATE_RPC", "https://mainnet.base.org")
w3 = Web3(Web3.HTTPProvider(RPC))

DP   = Web3.to_checksum_address(C.AAVE_DATA_PROVIDER)
POOL = Web3.to_checksum_address(C.AAVE_POOL_ADDRESS)

_DP_ABI = [
    {"inputs":[{"name":"asset","type":"address"},{"name":"user","type":"address"}],
     "name":"getUserReserveData",
     "outputs":[{"name":"currentATokenBalance","type":"uint256"},
                {"name":"currentStableDebt","type":"uint256"},
                {"name":"currentVariableDebt","type":"uint256"},
                {"name":"principalStableDebt","type":"uint256"},
                {"name":"scaledVariableDebt","type":"uint256"},
                {"name":"stableBorrowRate","type":"uint256"},
                {"name":"liquidityRate","type":"uint256"},
                {"name":"stableRateLastUpdated","type":"uint40"},
                {"name":"usageAsCollateralEnabled","type":"bool"}],
     "stateMutability":"view","type":"function"}]
_POOL_ABI = [
    {"inputs":[{"name":"user","type":"address"}],"name":"getUserAccountData",
     "outputs":[{"name":"totalCollateralBase","type":"uint256"},
                {"name":"totalDebtBase","type":"uint256"},
                {"name":"availableBorrowsBase","type":"uint256"},
                {"name":"currentLiquidationThreshold","type":"uint256"},
                {"name":"ltv","type":"uint256"},
                {"name":"healthFactor","type":"uint256"}],
     "stateMutability":"view","type":"function"}]
_FEED_ABI = [{"inputs":[],"name":"latestRoundData",
     "outputs":[{"name":"roundId","type":"uint80"},{"name":"answer","type":"int256"},
                {"name":"startedAt","type":"uint256"},{"name":"updatedAt","type":"uint256"},
                {"name":"answeredInRound","type":"uint80"}],
     "stateMutability":"view","type":"function"}]

dp   = w3.eth.contract(address=DP,   abi=_DP_ABI)
pool = w3.eth.contract(address=POOL, abi=_POOL_ABI)

def _reserve(addr, user):
    """getUserReserveData с allowFailure (как aggregate3): не-Aave резервы ревертят."""
    try:
        return dp.functions.getUserReserveData(Web3.to_checksum_address(addr), user).call()
    except Exception:
        return None

def oracle_price(sym: str) -> float:
    if sym in C.STABLECOINS:
        return 1.0
    feed = C.CHAINLINK_FEEDS.get(sym)
    if not feed:
        return 0.0
    c = w3.eth.contract(address=Web3.to_checksum_address(feed), abi=_FEED_ABI)
    return c.functions.latestRoundData().call()[1] / 1e8

# Кэш live-цен волатильных активов
_PRICES = {s: oracle_price(s) for s in ("WBTC", "WETH", "ARB", "LINK")}
def price(sym: str) -> float:
    return 1.0 if sym in C.STABLECOINS else _PRICES.get(sym, 0.0)

def analyze(borrower: str):
    b = Web3.to_checksum_address(borrower)
    acc = pool.functions.getUserAccountData(b).call()
    total_debt_usd = acc[1] / 1e8
    hf = acc[5] / 1e18 if acc[5] < (1<<255) else float("inf")
    eff_lt = acc[3] / 10000.0
    if total_debt_usd == 0:
        return f"{borrower[:10]}  НЕТ ДОЛГА (позиция закрыта/ликвидирована) — fetch вернул бы []"

    # ── best collateral (как в fetcher: только COLLATERAL_WHITELIST) ──
    best_coll = None
    for addr, info in C.COLLATERAL_WHITELIST.items():
        r = _reserve(addr, b)
        if r is None:
            continue
        atoken, use_coll = r[0], r[8]
        if atoken == 0 or not use_coll:
            continue
        p = price(info["symbol"])
        if not p:
            continue
        toks = atoken / 10**info["decimals"]
        usd = toks * p
        if best_coll is None or usd > best_coll["usd"]:
            best_coll = {"symbol": info["symbol"], "tokens": toks, "usd": usd,
                         "price": p, "lt": info["liq_threshold"]}
    if best_coll is None:
        return f"{borrower[:10]}  best_collateral=None — fetch вернул бы [] (СТАРОЕ поведение)"

    # ── debts ──
    all_debts = []
    for addr, info in C.DEBT_TOKENS.items():
        r = _reserve(addr, b)
        if r is None:
            continue
        dwei = r[1] + r[2]
        if dwei == 0:
            continue
        p = price(info["symbol"])
        if not p:
            continue
        toks = dwei / 10**info["decimals"]
        all_debts.append({"symbol": info["symbol"], "tokens": toks, "usd": toks*p, "price": p})
    if not all_debts:
        return f"{borrower[:10]}  нет долговых ног"
    all_debts.sort(key=lambda d: d["usd"], reverse=True)
    coll_sym = best_coll["symbol"]
    best_debt = next((d for d in all_debts if d["symbol"] != coll_sym), all_debts[0])

    # ── debt-side liq_price для волатильной ноги (fetcher:354-373) ──
    total_collateral_adjusted = hf * total_debt_usd
    lines = []
    for d in all_debts:
        if d["symbol"] in C.STABLECOINS or d["tokens"] <= 0:
            continue
        other = max(0.0, total_debt_usd - d["usd"])
        dlp = max(0.0, (total_collateral_adjusted - other) / d["tokens"])
        cur = d["price"]
        gap = (dlp/cur - 1)*100 if cur else 0
        lines.append(f"      debt {d['symbol']}: cur=${cur:,.2f} debt_liq_price=${dlp:,.2f} (+{gap:.1f}% до ликв)")

    swap = C.get_swap_path_info(coll_sym, best_debt["symbol"])
    same = C.is_same_asset_pair(coll_sym, best_debt["symbol"])
    out = [f"{borrower[:10]}  hf={hf:.4f} debt=${total_debt_usd:,.2f} eff_lt={eff_lt:.3f}",
           f"      best_collateral={coll_sym} (${best_coll['usd']:,.2f})  best_debt={best_debt['symbol']} (${best_debt['usd']:,.2f})",
           f"      pair={coll_sym}/{best_debt['symbol']}  same_asset={same}  swap={swap['fee1']}{'+'+str(swap['fee2']) if swap['fee2'] else ''} multihop={swap['multihop']}"]
    out += lines
    is_stable_coll = coll_sym in C.STABLECOINS
    out.append(f"      → {'✅ СТЕЙБЛ-ЗАЛОГ собран (раньше был []) ' if is_stable_coll else 'обычная позиция '}"
               f"{'+ debt-side тригер есть' if lines else '(нет волатильной ноги — only collateral-side)'}")
    return "\n".join(out)

if __name__ == "__main__":
    print(f"RPC={RPC} block={w3.eth.block_number}")
    print(f"live prices: WBTC=${_PRICES['WBTC']:,.0f} WETH=${_PRICES['WETH']:,.0f}\n")
    borrowers = sys.argv[1:] or [
        "0xBf57c2263ee3947d6C57fcdBe75ef90b8efeEc8e",  # USDT/WBTC
        "0x4A462A9551f2d1FCd987bb917D604842a7883a47",  # USDC/WBTC
        "0x3B900fA7B81Cc079f4E357DF2aAA065d00362AF1",  # USDC/WBTC
        "0x82A364defe4E10e75F7a2d77964312E0906ef6c8",  # USDC/WETH
        "0x5248C16A765E33A5b8B52931Aa4A45779D9EA635",  # USDC.e/USDC.e
    ]
    for bo in borrowers:
        try:
            print(analyze(bo)); print()
        except Exception as e:
            print(f"{bo[:10]}  ERROR {type(e).__name__}: {e}\n")
