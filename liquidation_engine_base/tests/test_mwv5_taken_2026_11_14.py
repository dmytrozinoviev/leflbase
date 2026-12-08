"""MWV5 + MTKP (14.11.2026): ночь 13→14.11 — два платных выстрела Moonwell по уже взятым заёмщикам.

Цепь: cbXRP 0x35a1481b — чужая платная ликвидация 57163406 idx 22 (долг 11 633.57 → 5 817.95 USDC), наш
liquidatePaid (KEY_1 nonce 359) подписан в 02:24:16, лёг в 57163408 → флеш → обёртка отказала → Skipped(8),
1 170 031 газа (−$14); 0x16a99195 то же на 3 блока (−$7). Метку «взят» ставила только сверка MW_TG (~9 с).
MWV5: граница долга заёмщика в битах 64..127 deadline → Skipped(10) за ≈60k газа (форк D2).
MTKP: LiquidateBorrow из пуша denim сразу в mark_taken.
"""
import config
from services import receipt_collector as rc
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

TS = 1794623072
MIN_REDEEM = 2995195941
DEADLINE_V4 = TS | (MIN_REDEEM << 128)          # аргумент нашей tx 0xae75c71c (V4)
DEBT_PLAN = 11633573227                          # borrowBalanceStored до конкурента (блок 57163405)
DEBT_AFTER = 5817951506                          # после чужой ликвидации (57163406)


def _sol_debt_floor(deadline: int) -> int:
    """MoonwellLiquidatorV5.debtFloor: f = uint64(deadline >> 64); (f >> 8) << (f & 0xff)."""
    f = (deadline >> 64) & ((1 << 64) - 1)
    return ((f >> 8) << (f & 0xFF)) & ((1 << 256) - 1)


def test_pack_debt_floor_roundtrip_matches_contract():
    for v in (1, 255, (1 << 56) - 1, 1 << 56, DEBT_PLAN * 3 // 4, 123456789 * 10 ** 18, (1 << 200) + 12345):
        got = _sol_debt_floor(shot.pack_debt_floor(v))
        assert got <= v and v - got <= v >> 55, (v, got)       # вниз, точность 2^-55
    assert shot.pack_debt_floor(0) == 0


def test_pack_deadline_v5_keeps_v4_bits(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", True)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V5", False)
    assert shot.pack_deadline(TS, MIN_REDEEM, DEBT_PLAN) == DEADLINE_V4          # без V5 — как было
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V5", True)
    d = shot.pack_deadline(TS, MIN_REDEEM, DEBT_PLAN * 3 // 4)
    assert d & ((1 << 64) - 1) == TS and d >> 128 == MIN_REDEEM
    floor = _sol_debt_floor(d)
    assert DEBT_AFTER < floor <= DEBT_PLAN * 3 // 4                               # ночь: взятый → Skipped(10)
    assert shot.pack_deadline(TS, MIN_REDEEM, 0) == DEADLINE_V4                   # без границы долга — V4


def test_floor_debt_from_pair(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_MIN_DEBT_FRAC", 0.75)
    assert shot.floor_debt({"debt": DEBT_PLAN}) == DEBT_PLAN * 3 // 4
    assert shot.floor_debt({}) == 0
    monkeypatch.setattr(config, "MOONWELL_MIN_DEBT_FRAC", 0.0)
    assert shot.floor_debt({"debt": DEBT_PLAN}) == 0


def test_encode_paid_carries_debt_floor(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", True)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V5", True)
    from eth_abi import decode
    cd = shot.encode_liquidate_paid("0x" + "ed" * 20, "0x" + "b4" * 20, "0x" + "35" * 20, 5816787718, 500122, TS,
                                    "0x" + "b6" * 20, [], {}, MIN_REDEEM, DEBT_PLAN * 3 // 4)
    args = decode(["address", "address", "address", "uint256", "uint256", "uint256", "address",
                   "(uint256,(uint8,address,address,bytes)[])[]"], cd[4:])
    assert args[5] & ((1 << 64) - 1) == TS and args[5] >> 128 == MIN_REDEEM
    assert DEBT_AFTER < _sol_debt_floor(args[5]) <= DEBT_PLAN * 3 // 4


def test_skipped_10_is_competitor():
    assert rc._MW_SKIP_CATEGORY[10][0] == "competitor"


def _liq_log(borrower: str, block: int) -> dict:
    w = lambda x: x.lower().replace("0x", "").rjust(64, "0")                          # noqa: E731
    data = "0x" + w("0x" + "6d" * 20) + w(borrower) + w(hex(5816 * 10 ** 6)) + w("0x" + "b4" * 20) + w("0x1")
    return {"data": data, "blockNumber": hex(block), "topics": []}


def test_liquidate_push_marks_taken(monkeypatch):
    monkeypatch.setattr(mw, "enabled", lambda: True)
    monkeypatch.setattr(config, "MOONWELL_REST_PUSH", True)
    monkeypatch.setattr(config, "MOONWELL_TAKEN_PUSH", True)
    monkeypatch.setattr(config, "MOONWELL_TAKEN_HOLD_SEC", 30.0)
    b = "0x35a1481b16f24d350a2bf1e5a973dc8fd8420c94"
    shot._taken.pop(b, None)
    mw.on_liquidate_push(_liq_log(b, 57163406))
    tk = shot.taken_recently(b)
    assert tk is not None and tk[0] == 57163406
    shot._taken.pop(b, None)


def test_liquidate_push_flag_off(monkeypatch):
    monkeypatch.setattr(mw, "enabled", lambda: True)
    monkeypatch.setattr(config, "MOONWELL_REST_PUSH", True)
    monkeypatch.setattr(config, "MOONWELL_TAKEN_PUSH", False)
    b = "0x16a991956e8e6c2a73eefdcb4646fc59bae97210"
    shot._taken.pop(b, None)
    mw.on_liquidate_push(_liq_log(b, 57165051))
    assert shot.taken_recently(b) is None
