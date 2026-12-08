"""GF (07.11): minGross пачки V6 при подписи ≥ газа взятой tx при её ставке — проверка на цепи до флеш-займа."""
from eth_abi import decode

import config
from workers import v6_batch as v6

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBXRP = "0xcb585250f852C6c6bf90434AB21A00f02833a4af"
ORACLE = "0x" + "33" * 20
IRM = "0x" + "44" * 20
POOL = "0x" + "55" * 20
TYPES = ["(address,address,address,address,uint256)", "address[]", "uint256", "uint256", "uint256",
         "uint256", "uint256", "(uint256,(uint8,address,address,bytes)[])[]"]
USD_RAW = 10 ** 6                       # USDC: $1 = 1e6


def _plan(gas=2_480_000, min_gross_usd=0.3):
    cd = v6.encode_batch((USDC, CBXRP, ORACLE, IRM, 860000000000000000), ["0x" + "11" * 20, "0x" + "22" * 20],
                         50_000, int(min_gross_usd * USD_RAW), 50_000, 7, 9, [(0, [(0, POOL, USDC, b"\x01\x02")])])
    return {"calldata": cd, "gas": gas, "usd_raw": USD_RAW}


def test_floor_lifts_min_gross_only(monkeypatch):
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 1.2, raising=False)
    monkeypatch.setattr(config, "V6_VT_PAYBACK_GAS_FRAC", 0.5, raising=False)
    p = _plan()
    # 2322 dust: лимит 2.48M, tip 7 gwei, base ≈0.006 → газ взятой ≈1.24M × 7.006 gwei × $2233 ≈ $19.4; ×1.2 ≈ $23.3
    cd = v6.with_gas_floor(p, 7_000_000_000, 6_000_000, eth_usd=2233.0)
    out = decode(TYPES, cd[4:])
    orig = decode(TYPES, p["calldata"][4:])
    assert cd[:4] == p["calldata"][:4]
    assert 23.0 < out[3] / USD_RAW < 23.6
    assert out[:3] == orig[:3] and out[4:] == orig[4:]   # тронут только minGross
    assert 23.0 < p["gross_floor_usd"] < 23.6
    # $3.07 одной цели 2322 < порога → контракт вышел бы BatchSkipped(min_gross) ≈90k газа
    assert 3.07 < out[3] / USD_RAW


def test_floor_never_lowers_config_min(monkeypatch):
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 1.2, raising=False)
    p = _plan(gas=300_000, min_gross_usd=50.0)
    cd = v6.with_gas_floor(p, 1_000_000_000, 6_000_000, eth_usd=2233.0)
    assert cd == p["calldata"]
    assert p["gross_floor_usd"] == 50.0


def test_floor_off_or_no_price(monkeypatch):
    p = _plan()
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 0.0, raising=False)
    assert v6.with_gas_floor(p, 7_000_000_000, 6_000_000, eth_usd=2233.0) == p["calldata"]
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 1.2, raising=False)
    assert v6.with_gas_floor(p, 7_000_000_000, 6_000_000, eth_usd=0.0) == p["calldata"]
    assert v6.with_gas_floor(dict(p, usd_raw=0), 7_000_000_000, 6_000_000, eth_usd=2233.0) == p["calldata"]


def test_higher_tip_on_replace_raises_floor(monkeypatch):
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 1.2, raising=False)
    p = _plan()
    lo = decode(TYPES, v6.with_gas_floor(p, 7_000_000_000, 6_000_000, eth_usd=2233.0)[4:])[3]
    hi = decode(TYPES, v6.with_gas_floor(p, 25_000_000_000, 6_000_000, eth_usd=2233.0)[4:])[3]
    assert hi > 3 * lo
    assert decode(TYPES, p["calldata"][4:])[3] == int(0.3 * USD_RAW)   # план не мутирован — замена считает заново
