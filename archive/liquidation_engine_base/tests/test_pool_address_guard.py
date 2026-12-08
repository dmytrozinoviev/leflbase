"""
Test-guard for hardcoded token/pool addresses (§7-R P0 fix session, 2026-08-12).

Catches the "address exists on Base but is a DIFFERENT pair" class of bug: an address
carried over from v3 (Arbitrum) that happens to resolve to *some* live contract on Base,
just not the one the symbol/pair label claims. Plain eth_getCode presence checks (Phase 2)
don't catch this — code presence isn't correctness. This is exactly how the Fluid pool
bug slipped through: workers/dex_liquidity_worker.py's "weETH Fluid pool" address was
byte-for-byte the Arbitrum one, which on Base resolves to a real but unrelated
wstETH/ETH pool (see docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §7-R). The
Fluid entries themselves are gone now (Fluid venue disabled), but the same mistake can
recur for any other hardcoded address — this guard is the general-purpose check.

Requires live RPC — everything here is marked `network` and SKIPPED (not failed) if the
endpoint is unreachable, so it never blocks the offline unit suite (see tests/conftest.py:
"unit-тесты не трогают сеть"). Run explicitly before any mainnet deploy:
    pytest -m network tests/test_pool_address_guard.py -v
"""

import os
import time

import pytest
from web3 import Web3

pytestmark = pytest.mark.network

_RPC_URL = os.environ.get("RPC_WARM", "https://mainnet.base.org")
_BASE_CHAIN_ID = 8453

_ERC20_ABI = [{
    "name": "symbol", "outputs": [{"type": "string"}], "inputs": [],
    "stateMutability": "view", "type": "function",
}]
_UNIV3_POOL_ABI = [
    {"name": "token0", "outputs": [{"type": "address"}], "inputs": [],
     "stateMutability": "view", "type": "function"},
    {"name": "token1", "outputs": [{"type": "address"}], "inputs": [],
     "stateMutability": "view", "type": "function"},
]


@pytest.fixture(scope="module")
def w3():
    _w3 = Web3(Web3.HTTPProvider(_RPC_URL, request_kwargs={"timeout": 8}))
    try:
        connected = _w3.is_connected() and _w3.eth.chain_id == _BASE_CHAIN_ID
    except Exception as e:
        pytest.skip(f"Base RPC unreachable at {_RPC_URL}: {e}")
        return
    if not connected:
        pytest.skip(f"Base RPC unreachable/wrong chain at {_RPC_URL}")
    return _w3


def _with_retry(fn, tries: int = 5, base_delay: float = 1.0):
    """Free public Base RPCs (mainnet.base.org) 429 under back-to-back calls this
    module makes no attempt to batch (unlike the real worker's Multicall3 usage) —
    it's a guard test, not a hot path. Retry with backoff rather than failing on
    rate-limit noise, which would defeat the point of a correctness guard."""
    last_exc = None
    for attempt in range(tries):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            if "429" not in str(e) and "Too Many Requests" not in str(e):
                raise
            time.sleep(base_delay * (2 ** attempt))
    raise last_exc


def _symbol(w3, addr: str) -> str:
    c = w3.eth.contract(address=Web3.to_checksum_address(addr), abi=_ERC20_ABI)
    return _with_retry(lambda: c.functions.symbol().call())


def _token0_token1(w3, pool_addr: str) -> tuple[str, str]:
    c = w3.eth.contract(address=Web3.to_checksum_address(pool_addr), abi=_UNIV3_POOL_ABI)
    return (
        _with_retry(lambda: c.functions.token0().call()),
        _with_retry(lambda: c.functions.token1().call()),
    )


# ── Target 1: config.py token whitelists ────────────────────────────────────────

def test_collateral_whitelist_symbols_match_onchain(w3):
    import config
    mismatches = []
    for addr, info in config.COLLATERAL_WHITELIST.items():
        expected = info["symbol"]
        try:
            actual = _symbol(w3, addr)
        except Exception as e:
            mismatches.append(f"{expected} ({addr}): symbol() call failed — {e}")
            continue
        if actual != expected:
            mismatches.append(f"{addr}: code says symbol={expected!r}, on-chain symbol()={actual!r}")
    assert not mismatches, "COLLATERAL_WHITELIST address/symbol mismatch:\n" + "\n".join(mismatches)


def test_debt_tokens_symbols_match_onchain(w3):
    import config
    mismatches = []
    for addr, info in config.DEBT_TOKENS.items():
        expected = info["symbol"]
        try:
            actual = _symbol(w3, addr)
        except Exception as e:
            mismatches.append(f"{expected} ({addr}): symbol() call failed — {e}")
            continue
        if actual != expected:
            mismatches.append(f"{addr}: code says symbol={expected!r}, on-chain symbol()={actual!r}")
    assert not mismatches, "DEBT_TOKENS address/symbol mismatch:\n" + "\n".join(mismatches)


# ── Target 2: workers/dex_liquidity_worker.py hardcoded LST/Aerodrome addresses ─

def test_aerodrome_lst_pools_match_expected_pair(w3):
    """_AERODROME_LST_POOLS: (pool_addr, token_addr) per symbol. Verify the token
    address really is `sym`, and the pool's token0/token1 is exactly
    {token_addr, WETH} — not some other pair that happens to share an address
    space collision with a stale v3 address."""
    from workers.dex_liquidity_worker import _AERODROME_LST_POOLS, _AERODROME_WETH_ADDR
    mismatches = []
    for sym, (pool_addr, token_addr) in _AERODROME_LST_POOLS.items():
        try:
            actual_sym = _symbol(w3, token_addr)
        except Exception as e:
            mismatches.append(f"{sym}: token symbol() call failed for {token_addr} — {e}")
            continue
        if actual_sym != sym:
            mismatches.append(f"{sym}: token address {token_addr} is actually {actual_sym!r}")
            continue
        try:
            t0, t1 = _token0_token1(w3, pool_addr)
        except Exception as e:
            mismatches.append(f"{sym}: pool token0/token1 call failed for {pool_addr} — {e}")
            continue
        pair = {t0.lower(), t1.lower()}
        expected_pair = {token_addr.lower(), _AERODROME_WETH_ADDR.lower()}
        if pair != expected_pair:
            mismatches.append(
                f"{sym}: pool {pool_addr} token0/token1={t0}/{t1} does not match expected "
                f"({token_addr}, {_AERODROME_WETH_ADDR}) — wrong pool for this pair"
            )
    assert not mismatches, "Aerodrome LST pool mismatch:\n" + "\n".join(mismatches)


def test_lst_weth_pairs_and_tbtc_match_expected_symbol(w3):
    """_LST_WETH_PAIRS + _TBTC_ADDR: hardcoded token addresses fed into
    Factory.getPool() to RESOLVE a pool dynamically. A wrong token address here
    is the exact Fluid-bug failure class: getPool() doesn't validate caller intent,
    it just returns whatever pool exists for the (possibly wrong) pair."""
    from workers.dex_liquidity_worker import _LST_WETH_PAIRS, _TBTC_ADDR
    mismatches = []
    for coll_sym, coll_addr, coll_dec, debt_addr, debt_dec, fee, is_primary in _LST_WETH_PAIRS:
        try:
            actual = _symbol(w3, coll_addr)
        except Exception as e:
            mismatches.append(f"{coll_sym}: symbol() call failed for {coll_addr} — {e}")
            continue
        if actual != coll_sym:
            mismatches.append(f"{coll_sym}: address {coll_addr} is actually {actual!r}")
    try:
        actual_tbtc = _symbol(w3, _TBTC_ADDR)
        if actual_tbtc != "tBTC":
            mismatches.append(f"tBTC: address {_TBTC_ADDR} is actually {actual_tbtc!r}")
    except Exception as e:
        mismatches.append(f"tBTC: symbol() call failed for {_TBTC_ADDR} — {e}")
    assert not mismatches, "LST/WETH pair or tBTC address mismatch:\n" + "\n".join(mismatches)


# ── Target 3: config.AERODROME_LEGS — the Morpho path's swap venue (B3в, 2026-08-14) ──

def test_aerodrome_legs_pools_match_pair_and_factory(w3):
    """Every leg the Morpho contract can be told to swap through must (a) be the pool for
    exactly that token pair, (b) carry the tickSpacing the calldata will pass, and (c) come
    from the factory OUR router routes through.

    (c) is not pedantry: Base has several Aerodrome deployments (dexpaprika lists an
    "Aerodrome SlipStream 3" with its own pools for the same pairs). A pool from a foreign
    factory is a live, correct-looking contract that our router simply cannot reach — the
    exact "address exists but is the wrong thing" class this file was written for, and it
    would surface as a revert on a live liquidation.
    """
    import config
    from eth_abi import encode as _encode

    router = Web3.to_checksum_address(config.AERODROME_ROUTER_ADDRESS)
    factory = w3.eth.call({"to": router, "data": Web3.keccak(text="factory()")[:4]})
    factory = Web3.to_checksum_address("0x" + factory.hex()[-40:])

    get_pool = Web3.keccak(text="getPool(address,address,int24)")[:4]
    mismatches = []
    for (a_sym, b_sym), leg in config.AERODROME_LEGS.items():
        a_addr, b_addr = config.token_address(a_sym), config.token_address(b_sym)
        if not (a_addr and b_addr):
            mismatches.append(f"{a_sym}/{b_sym}: symbol not resolvable to an address")
            continue
        for sym, addr in ((a_sym, a_addr), (b_sym, b_addr)):
            try:
                if _symbol(w3, addr) != sym:
                    mismatches.append(f"{sym}: address {addr} is actually {_symbol(w3, addr)!r}")
            except Exception as e:
                mismatches.append(f"{sym}: symbol() call failed for {addr} — {e}")
        try:
            data = get_pool + _encode(["address", "address", "int24"],
                                      [Web3.to_checksum_address(a_addr),
                                       Web3.to_checksum_address(b_addr),
                                       leg["tick_spacing"]])
            resolved = "0x" + w3.eth.call({"to": factory, "data": data}).hex()[-40:]
        except Exception as e:
            mismatches.append(f"{a_sym}/{b_sym}: factory getPool() failed — {e}")
            continue
        if resolved.lower() != leg["pool"].lower():
            mismatches.append(
                f"{a_sym}/{b_sym} ts={leg['tick_spacing']}: config says {leg['pool']}, "
                f"factory {factory} resolves {resolved} — wrong pool, wrong tickSpacing, "
                f"or a pool from a foreign Aerodrome deployment"
            )
    assert not mismatches, "AERODROME_LEGS pool mismatch:\n" + "\n".join(mismatches)
