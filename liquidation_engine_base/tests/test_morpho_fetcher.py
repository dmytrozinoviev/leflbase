"""
Sprint S1 (Phase C / C4) — MorphoPositionsFetcher read model.

Deterministic, offline (no network / DB): the per-market HF math (oracle 1e36, market()
shares→assets, position() decode), liq_price, LIF-from-lltv, market-match, the in-memory
compute_live_hf_morpho, and a full fetch_multi_user_positions round-trip driven through a
fake Web3 whose eth.call returns real ABI-encoded aggregate3 payloads. Nothing writes/fires.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from eth_abi import encode as abi_encode
from web3 import Web3

import services.morpho_positions_fetcher as mf
from services.morpho_positions_fetcher import (
    ORACLE_PRICE_SCALE,
    MorphoPositionsFetcher,
    _bonus_from_lltv,
    compute_live_hf_morpho,
    compute_position_metrics,
    get_market_params,
    market_for_pair,
    register_markets,
    clear_markets,
)

# ── Dummy token addresses ──────────────────────────────────────────────────────────
# NOT actually chain-agnostic despite the old comment here: market_for_pair() resolves
# symbols via config._get_symbol(address), so these must match config.py's real (Base)
# addresses for the symbol lookup to succeed. Updated 2026-08-05 (Phase 5) to the real
# Base addresses now in config.COLLATERAL_WHITELIST/DEBT_TOKENS.
WETH = "0x4200000000000000000000000000000000000006"
WBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"  # cbBTC — see config.WBTC_ADDRESS
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDT = "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"
ORACLE_1 = "0x0000000000000000000000000000000000000A11"
ORACLE_2 = "0x0000000000000000000000000000000000000A22"
IRM = "0x0000000000000000000000000000000000000B00"

LLTV_86 = 860000000000000000   # 0.86e18
LLTV_945 = 945000000000000000  # 0.945e18


def _mid(tag: str) -> str:
    """Deterministic fake 32-byte market id (hex, no prefix) from a short tag."""
    return Web3.keccak(text=tag).hex()


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_markets()
    yield
    clear_markets()


# ── LIF from lltv (plan §3.6) ─────────────────────────────────────────────────────
def test_lif_from_lltv():
    # LIF = min(1.15, 1/(0.3·lltv + 0.7)); bonus = LIF − 1.
    assert _bonus_from_lltv(0.86) == pytest.approx(1.0 / (0.3 * 0.86 + 0.7) - 1.0, rel=1e-9)
    assert _bonus_from_lltv(0.945) == pytest.approx(1.0 / (0.3 * 0.945 + 0.7) - 1.0, rel=1e-9)
    # β-curve (plan §3.6): 0.86 → ~4.4%, 0.945 → ~1.7%.
    assert 0.043 < _bonus_from_lltv(0.86) < 0.045
    assert 0.016 < _bonus_from_lltv(0.945) < 0.018
    # Cap: very low lltv → clamped to MAX_LIF−1 = 0.15.
    assert _bonus_from_lltv(0.10) == pytest.approx(0.15, rel=1e-9)
    # Degenerate lltv → fallback 0.05.
    assert _bonus_from_lltv(0.0) == 0.05
    assert _bonus_from_lltv(1.0) == 0.05


# ── HF / liq_price math (integer-precise, ported from v2) ─────────────────────────
def test_compute_metrics_basic_weth_usdc():
    # 1 WETH collateral @ $2000, 1500 USDC borrow, lltv 0.86.
    # oracle price = collateral price in loan raw units × 1e36:
    #   coll_value_raw = collateral_raw × price / 1e36 must equal 2000 USDC = 2000e6.
    #   collateral_raw = 1e18 → price = 2000e6 × 1e36 / 1e18 = 2000 × 1e24.
    price = 2000 * 10**24
    m = compute_position_metrics(
        collateral_raw=10**18, borrow_shares=1500 * 10**6,
        total_borrow_assets=10**9, total_borrow_shares=10**9,  # 1:1 exchange rate
        oracle_price=price, lltv_wad=LLTV_86,
        collateral_decimals=18, loan_decimals=6,
        collateral_price_usd=2000.0, loan_price_usd=1.0,
    )
    assert m is not None
    assert m["coll_value_raw"] == 2000 * 10**6
    assert m["borrow_raw"] == 1500 * 10**6
    # HF = 2000e6 × 0.86 / 1500e6 = 1.1466…
    assert m["hf"] == pytest.approx(2000 * 0.86 / 1500, rel=1e-9)
    assert m["debt_usd"] == pytest.approx(1500.0, rel=1e-9)
    assert m["coll_usd"] == pytest.approx(2000.0, rel=1e-9)
    # liq_price = coll_price / hf.
    assert m["liq_price"] == pytest.approx(2000.0 / m["hf"], rel=1e-9)


def test_compute_metrics_liquidatable_below_one():
    price = 2000 * 10**24
    m = compute_position_metrics(
        collateral_raw=10**18, borrow_shares=1900 * 10**6,
        total_borrow_assets=10**9, total_borrow_shares=10**9,
        oracle_price=price, lltv_wad=LLTV_86,
        collateral_decimals=18, loan_decimals=6,
        collateral_price_usd=2000.0, loan_price_usd=1.0,
    )
    assert m is not None
    # HF = 2000×0.86/1900 = 0.905 < 1 → liquidatable.
    assert m["hf"] == pytest.approx(2000 * 0.86 / 1900, rel=1e-9)
    assert m["hf"] < 1.0


def test_compute_metrics_exchange_rate_applied():
    # totalBorrowAssets 2×shares → shares→assets doubles the borrow.
    price = 2000 * 10**24
    m = compute_position_metrics(
        collateral_raw=10**18, borrow_shares=750 * 10**6,
        total_borrow_assets=2 * 10**9, total_borrow_shares=10**9,
        oracle_price=price, lltv_wad=LLTV_86,
        collateral_decimals=18, loan_decimals=6,
        collateral_price_usd=2000.0, loan_price_usd=1.0,
    )
    assert m["borrow_raw"] == 1500 * 10**6   # 750 shares × 2.0 rate


@pytest.mark.parametrize("kw", [
    {"collateral_raw": 0},
    {"borrow_shares": 0},
    {"total_borrow_shares": 0},
    {"oracle_price": 0},
])
def test_compute_metrics_guards_return_none(kw):
    base = dict(
        collateral_raw=10**18, borrow_shares=1500 * 10**6,
        total_borrow_assets=10**9, total_borrow_shares=10**9,
        oracle_price=2000 * 10**24, lltv_wad=LLTV_86,
        collateral_decimals=18, loan_decimals=6,
        collateral_price_usd=2000.0, loan_price_usd=1.0,
    )
    base.update(kw)
    assert compute_position_metrics(**base) is None


# ── Market registry + market-match by (coll, loan) ────────────────────────────────
def test_register_markets_normalizes_and_dedups():
    mid = _mid("weth-usdc")
    n = register_markets({
        "0x" + mid: {"loanToken": USDC.lower(), "collateralToken": WETH.lower(),
                     "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86},
    })
    assert n == 1
    # Re-registering the same id (different prefix casing) is a no-op.
    assert register_markets({mid: {"loanToken": USDC, "collateralToken": WETH,
                                   "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86}}) == 0
    params = get_market_params()[mid]
    assert params["loanToken"] == Web3.to_checksum_address(USDC)
    assert params["collateralToken"] == Web3.to_checksum_address(WETH)
    assert params["lltv_wad"] == LLTV_86


def test_market_for_pair_matches_both_tokens():
    mid_usdc = _mid("weth-usdc")
    mid_usdt = _mid("weth-usdt")
    register_markets({
        mid_usdc: {"loanToken": USDC, "collateralToken": WETH,
                   "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86},
        mid_usdt: {"loanToken": USDT, "collateralToken": WETH,
                   "oracle": ORACLE_2, "irm": IRM, "lltv_wad": LLTV_86},
    })
    m1 = market_for_pair("WETH", "USDC")
    m2 = market_for_pair("WETH", "USDT")
    assert m1 is not None and m1[0] == mid_usdc
    assert m2 is not None and m2[0] == mid_usdt
    # Wrong pair / unknown symbol → None.
    assert market_for_pair("WBTC", "USDC") is None
    assert market_for_pair("WETH", "DAI") is None


def test_market_for_pair_prefers_highest_lltv():
    lo = _mid("weth-usdc-lo")
    hi = _mid("weth-usdc-hi")
    register_markets({
        lo: {"loanToken": USDC, "collateralToken": WETH,
             "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86},
        hi: {"loanToken": USDC, "collateralToken": WETH,
             "oracle": ORACLE_2, "irm": IRM, "lltv_wad": LLTV_945},
    })
    m = market_for_pair("WETH", "USDC")
    assert m is not None and m[0] == hi


# ── compute_live_hf_morpho (in-memory USD-basis recompute) ────────────────────────
def _record(coll_tokens=1.0, borrow_tokens=1500.0, lltv=0.86,
            coll_sym="WETH", loan_sym="USDC"):
    return {
        "collateral_symbol": coll_sym, "debt_symbol": loan_sym, "lltv": lltv,
        "collateral_tokens": coll_tokens, "base_debt_tokens": borrow_tokens,
    }


def test_live_hf_stable_loan():
    rec = _record()
    hf = compute_live_hf_morpho(rec, lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s))
    assert hf == pytest.approx(1.0 * 2000.0 * 0.86 / 1500.0, rel=1e-9)


def test_live_hf_missing_price_returns_none():
    rec = _record()
    assert compute_live_hf_morpho(rec, lambda s: None if s == "WETH" else 1.0) is None


def test_live_hf_no_borrow_is_inf():
    rec = _record(borrow_tokens=0.0)
    hf = compute_live_hf_morpho(rec, lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s))
    assert hf == float("inf")


def test_live_hf_stable_loan_defaults_to_one():
    # USDC price missing but it's a stablecoin → treated as $1.
    rec = _record()
    hf = compute_live_hf_morpho(rec, lambda s: 2000.0 if s == "WETH" else None)
    assert hf == pytest.approx(2000.0 * 0.86 / 1500.0, rel=1e-9)


# ── Interface mirror ──────────────────────────────────────────────────────────────
def test_adapter_make_fetcher_returns_mirror():
    from core.adapters.morpho_adapter import MorphoAdapter
    a = MorphoAdapter(contract_address="0x" + "0" * 40)
    f = a.make_fetcher(MagicMock())
    assert isinstance(f, MorphoPositionsFetcher)
    assert hasattr(f, "fetch_user_positions")
    assert hasattr(f, "fetch_multi_user_positions")


# ── Full offline round-trip through a fake Web3 ───────────────────────────────────
def _agg3_payload(items):
    """Encode a list of (success: bool, inner: bytes) as aggregate3 return bytes."""
    return abi_encode(["(bool,bytes)[]"], [[(bool(s), bytes(b)) for s, b in items]])


def _market_ret(total_borrow_assets, total_borrow_shares):
    return abi_encode(["uint128"] * 6,
                      [0, 0, total_borrow_assets, total_borrow_shares, 0, 0])


def _oracle_ret(price):
    return abi_encode(["uint256"], [price])


def _position_ret(supply, borrow_shares, collateral):
    return abi_encode(["uint256", "uint128", "uint128"], [supply, borrow_shares, collateral])


def test_fetch_multi_round_trip(monkeypatch):
    """market-state agg → position agg → HF/liq_price → at-risk filter → best record.
    Exercises oracle 1e36, market() shares→assets, position() decode end-to-end offline."""
    monkeypatch.setattr(mf, "get_price",
                        lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))

    mid = _mid("weth-usdc")
    register_markets({
        mid: {"loanToken": USDC, "collateralToken": WETH,
              "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86},
    })

    risky = Web3.to_checksum_address("0x" + "1" * 40)   # HF ≈ 0.905 → liquidatable
    healthy = Web3.to_checksum_address("0x" + "2" * 40)  # HF ≈ 5.7 → filtered out
    price = 2000 * 10**24

    # Response queue matching the fetcher's call order:
    #   1) market-state agg: [market(mid), oracle.price()]
    #   2) one position agg for [risky, healthy] (order = _safe_checksums(addresses))
    responses = [
        _agg3_payload([(True, _market_ret(10**9, 10**9)),
                       (True, _oracle_ret(price))]),
        _agg3_payload([(True, _position_ret(0, 1900 * 10**6, 10**18)),   # risky
                       (True, _position_ret(0, 300 * 10**6, 10**18))]),   # healthy
    ]
    calls = {"n": 0}

    def fake_call(tx):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    w3 = MagicMock()
    w3.eth.call.side_effect = fake_call

    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    out = f.fetch_multi_user_positions([risky, healthy])

    assert set(out.keys()) == {risky, healthy}
    assert out[healthy] == []            # HF far above threshold → filtered
    assert len(out[risky]) == 1
    rec = out[risky][0]
    assert rec["protocol"] == "morpho"
    assert rec["market_id"] == mid
    assert rec["collateral_symbol"] == "WETH"
    assert rec["debt_symbol"] == "USDC"
    assert rec["health_factor"] == pytest.approx(2000 * 0.86 / 1900, rel=1e-9)
    assert rec["health_factor"] < 1.0
    assert rec["collateral_raw"] == 10**18
    assert rec["borrow_raw"] == 1900 * 10**6
    assert rec["debt_usd"] == pytest.approx(1900.0, rel=1e-9)
    assert rec["liq_price"] == pytest.approx(2000.0 / rec["health_factor"], rel=1e-9)
    assert 0.043 < rec["liq_bonus"] < 0.045   # LIF from lltv 0.86 (β-curve, plan §3.6)


def test_fetch_multi_raises_on_rpc_failure(monkeypatch):
    """Primary aggregate3 failure must propagate so the caller rotates providers."""
    monkeypatch.setattr(mf, "get_price", lambda s: 2000.0)
    register_markets({
        _mid("weth-usdc"): {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86},
    })
    w3 = MagicMock()
    w3.eth.call.side_effect = RuntimeError("429 too many requests")
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    with pytest.raises(RuntimeError):
        f.fetch_multi_user_positions([Web3.to_checksum_address("0x" + "1" * 40)])


def test_fetch_multi_empty_registry_returns_empty_lists(monkeypatch):
    monkeypatch.setattr(mf, "get_price", lambda s: 2000.0)
    w3 = MagicMock()
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    addr = Web3.to_checksum_address("0x" + "1" * 40)
    out = f.fetch_multi_user_positions([addr])
    assert out == {addr: []}
    w3.eth.call.assert_not_called()


# ── P0-1 (2026-08-21): «не смогли прочитать» ≠ «ликвидировать нечего» ─────────────
def test_unreadable_market_state_marks_borrower_unreadable(monkeypatch):
    """Оракул рынка ревертнул (success=false) → заёмщик уходит в unreadable, а не в «пусто».

    Ровно этот путь давал 11 966 эвикшенов за 142ч при 121 реальной ликвидации на Base:
    подвызов с success=false молча пропускался, рынок исчезал из state, его заёмщики
    получали `[]` — и воркер читал это как «позиция закрылась»."""
    monkeypatch.setattr(mf, "get_price", lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))
    mid = _mid("weth-usdc")
    register_markets({mid: {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86}})
    addr = Web3.to_checksum_address("0x" + "1" * 40)
    w3 = MagicMock()
    # market() ок, oracle.price() провалился → состояние рынка неполное
    w3.eth.call.return_value = _agg3_payload([(True, _market_ret(10**9, 10**9)),
                                              (False, b"")])
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    best, unreadable = f.fetch_multi_user_positions_ex([addr], market_borrowers={mid: {addr}})
    assert best == {addr: []}
    assert unreadable == {addr}


def test_zero_oracle_price_marks_borrower_unreadable(monkeypatch):
    """Оракул ответил нулём — HF не посчитать → тоже «не прочитали» (fail-closed)."""
    monkeypatch.setattr(mf, "get_price", lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))
    mid = _mid("weth-usdc")
    register_markets({mid: {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86}})
    addr = Web3.to_checksum_address("0x" + "1" * 40)
    w3 = MagicMock()
    w3.eth.call.return_value = _agg3_payload([(True, _market_ret(10**9, 10**9)),
                                              (True, _oracle_ret(0))])
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    _best, unreadable = f.fetch_multi_user_positions_ex([addr], market_borrowers={mid: {addr}})
    assert unreadable == {addr}


def test_failed_position_subcall_marks_borrower_unreadable(monkeypatch):
    """Рынок прочитан, но подвызов position() именно по этому адресу провалился."""
    monkeypatch.setattr(mf, "get_price", lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))
    mid = _mid("weth-usdc")
    register_markets({mid: {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86}})
    bad = Web3.to_checksum_address("0x" + "1" * 40)
    good = Web3.to_checksum_address("0x" + "2" * 40)
    responses = [
        _agg3_payload([(True, _market_ret(10**9, 10**9)),
                       (True, _oracle_ret(2000 * 10**24))]),
        _agg3_payload([(False, b""),                                    # bad
                       (True, _position_ret(0, 1900 * 10**6, 10**18))]),  # good → at-risk
    ]
    calls = {"n": 0}

    def fake_call(_tx):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    w3 = MagicMock()
    w3.eth.call.side_effect = fake_call
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    best, unreadable = f.fetch_multi_user_positions_ex(
        [bad, good], market_borrowers={mid: [bad, good]})   # список → порядок подвызовов задан
    assert unreadable == {bad}
    assert len(best[good]) == 1


def test_empty_registry_marks_all_unreadable(monkeypatch):
    """Пустой реестр рынков раньше эвиктил ВЕСЬ вотчлист разом (`return {a: [] ...}`)."""
    monkeypatch.setattr(mf, "get_price", lambda s: 2000.0)
    w3 = MagicMock()
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    addr = Web3.to_checksum_address("0x" + "1" * 40)
    best, unreadable = f.fetch_multi_user_positions_ex([addr])
    assert best == {addr: []}
    assert unreadable == {addr}


def test_readable_empty_market_is_not_unreadable(monkeypatch):
    """Прочитанный рынок без долгов (totalBorrowShares==0) — это «пусто», а не «не прочитали»:
    fail-closed не должен превращаться в вечно растущий вотчлист."""
    monkeypatch.setattr(mf, "get_price", lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))
    mid = _mid("weth-usdc")
    register_markets({mid: {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": ORACLE_1, "irm": IRM, "lltv_wad": LLTV_86}})
    addr = Web3.to_checksum_address("0x" + "1" * 40)
    w3 = MagicMock()
    w3.eth.call.return_value = _agg3_payload([(True, _market_ret(0, 0)),
                                              (True, _oracle_ret(2000 * 10**24))])
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    best, unreadable = f.fetch_multi_user_positions_ex([addr], market_borrowers={mid: {addr}})
    assert best == {addr: []}
    assert unreadable == set()


def test_active_borrowers_ex_reports_unread_batch():
    """Упавший по RPC батч — весь unread; иначе discovery пометит живых заёмщиков closed."""
    w3 = MagicMock()
    w3.eth.call.side_effect = RuntimeError("429 too many requests")
    a1 = Web3.to_checksum_address("0x" + "1" * 40)
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    active, unread = f.active_borrowers_ex({_mid("m"): {a1}})
    assert active == set()
    assert unread == {a1}
