"""17.10: отказ цены одного резерва (29–30.09.2026 AaveOracle.getAssetPrice(GNO) ревертил 12–18 ч) не валит ядро —
книга, опорные цены, локальный HF, eth_call-обнаружение; /stress — заряд книги. Против локального HTTP-узла."""
import time

from eth_abi import encode

from adapters.aave_v3 import hf as H
from adapters.aave_v3.book import Book, BookError
from core import config
from core.rpc import Pool
from tests.test_s3_trigger import ETH, GNO, _mc_node, _tr
from tests.test_s4_shot import _addr, _pos, _reserves
from tests.test_s8_fast import _Book, _ref
from triggers.chainlink_ocr import detect as D

POOL = "0xb50201558b00496a145fe76f7424749556e326d8"
SEL_ACC, SEL_CFG, SEL_EM = H.enc_account("0x" + "00" * 20)[:4], H.enc_user_cfg("0x" + "00" * 20)[:4], \
    H.enc_user_emode("0x" + "00" * 20)[:4]
SEL_BAL, SEL_PX = H.enc_balance("0x" + "00" * 20)[:4], H.enc_price("0x" + "00" * 20)[:4]


def _net(tmp_path):
    return config.load("gnosis", tmp_path / "none.env")


def _book(net, url, tmp_path):
    b = Book(net, read=Pool([url], "r", timeout=2, cooldown_s=0), logs=Pool([url], "l", timeout=2, cooldown_s=0),
             snap_path=tmp_path / "b.json.gz", log=lambda m: None)
    b.reserves = _reserves(net)
    return b


# ── книга ───────────────────────────────────────────────────────────────────────────────────────
def test_book_prices_keep_last_and_mark_unpriced(fake_node, tmp_path):
    net = _net(tmp_path)
    gno = _addr(net, "GNO")
    down = {"gno": True}

    def answer(target, cd, state, bo, block):
        if cd[:4] == SEL_PX:
            a = "0x" + cd[16:36].hex()
            return None if (a == gno and down["gno"]) else (100 * 10 ** 8).to_bytes(32, "big")
        raise AssertionError(cd[:4].hex())
    node = _mc_node(fake_node, answer, [])
    b = _book(net, node.url, tmp_path)
    seen = []
    b.on_price = lambda gone, back: seen.append((gone, back))
    b.prices = {gno: 123 * 10 ** 8}
    px = b._prices(10)
    assert px[gno] == 123 * 10 ** 8 and b.unpriced == {gno} and seen == [("GNO", "")]     # прошлая цена, пометка
    b._prices(11)
    assert len(seen) == 1                                                       # тревога — только на переходе
    down["gno"] = False
    assert b._prices(12)[gno] == 100 * 10 ** 8 and not b.unpriced and seen[-1] == ("", "GNO")


def test_book_refresh_keeps_position_when_pool_reverts(fake_node, tmp_path):
    net = _net(tmp_path)
    ok_u, bad_u = "0x" + "a1" * 20, "0x" + "a2" * 20
    weth, usdc = _addr(net, "WETH"), _addr(net, "USDCe")
    rs = _reserves(net)

    def answer(target, cd, state, bo, block):
        sel = cd[:4]
        user = "0x" + cd[16:36].hex()
        if sel == SEL_ACC:
            if user in (bad_u, "0x" + "a3" * 20):
                return None                                                     # пул ревертит: нет цены GNO
            return encode(["uint256"] * 6, [5000 * 10 ** 8, 3000 * 10 ** 8, 0, 8000, 7500, int(1.2e18)])
        if sel == SEL_CFG:
            return (0b11 << (2 * rs[weth].id) | 0b01 << (2 * rs[usdc].id)).to_bytes(32, "big")
        if sel == SEL_EM:
            return (0).to_bytes(32, "big")
        if sel == SEL_BAL:
            return (10 ** 18 if target in (rs[weth].a_token,) else 3000 * 10 ** 6 if target == rs[usdc].v_debt
                    else 0).to_bytes(32, "big")
        raise AssertionError(sel.hex())
    node = _mc_node(fake_node, answer, [])
    b = _book(net, node.url, tmp_path)
    old = H.Position(bad_u, 5, int(1.01e18), 1, 1, 0, 0)
    b.positions[bad_u] = old
    assert b.refresh([ok_u, bad_u], 10) == 1
    assert b.positions[bad_u] is old and b.stale_users == {bad_u}                # прежняя позиция, помечена
    assert b.positions[ok_u].hf == int(1.2e18) and b.positions[ok_u].block == 10
    assert b.stats["unpriced_refreshes"] == 1
    try:
        b.refresh([bad_u, "0x" + "a3" * 20], 11)                                # все упали — это сбой, не «пусто»
    except BookError:
        pass
    else:
        raise AssertionError("ожидали BookError")


# ── опорные цены, локальный HF, eth_call ────────────────────────────────────────────────────────
def test_ref_missing_reserve_skips_its_positions_only(fake_node, tmp_path):
    net = _net(tmp_path)
    u_eth, u_gno = "0x" + "b1" * 20, "0x" + "b2" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u_eth),
                       _pos(net, {"GNO": 400 * 10 ** 18}, {"USDCe": 19_000 * 10 ** 6}, user=u_gno)])
    det = D.Detector(net, book, log=lambda m: None)
    ref = _ref(net, block=99)
    ref.missing = {_addr(net, "GNO")}
    det.ref = ref
    d = det.detect(100, 1_800_000_000, [_tr(ETH, 1800 * 10 ** 8, 3), _tr(GNO, 90 * 10 ** 8, 4)], t_seen=time.time())
    assert d.mode == "local" and [h.user for h in d.hits] == [u_eth] and d.unpriced == [u_gno]
    assert u_gno not in d.hf_local and _addr(net, "GNO") not in d.prices


def test_refresh_ref_tolerates_one_reverting_price(fake_node, tmp_path):
    net = _net(tmp_path)
    det = D.Detector(net, _Book(net, []), log=lambda m: None)
    gno = _addr(net, "GNO")
    det.proxy = {a.aggregator: "0x" + "f0" * 20 for a in det.amap.values()}

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return None if "0x" + cd[16:36].hex() == gno else (7).to_bytes(32, "big")
        if cd == D.enc_price_cap():
            return encode(["int256"], [104_000_000])
        return encode(["int256"], [10 ** 8])
    node = _mc_node(fake_node, answer, [])
    det.ref_pool = Pool([node.url], "ref", timeout=2)
    ref = det.refresh_ref(5)
    assert ref.missing == {gno} and gno not in ref.prices and len(ref.prices) == len(_reserves(net)) - 1


def test_predict_skips_reverting_user_not_whole_detection(fake_node, tmp_path):
    net = _net(tmp_path)
    u1, u2 = "0x" + "c1" * 20, "0x" + "c2" * 20

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return None if "0x" + cd[16:36].hex() == _addr(net, "GNO") else (10 ** 8).to_bytes(32, "big")
        user = "0x" + cd[16:36].hex()
        return None if user == u2 else encode(["uint256"] * 6, [5, 4, 0, 8000, 7500, int(0.99e18)])
    node = _mc_node(fake_node, answer, [])
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u1),
                       _pos(net, {"GNO": 400 * 10 ** 18}, {"USDCe": 19_000 * 10 ** 6}, user=u2)])
    det = D.Detector(net, book, pool=Pool([node.url], "d", timeout=2), log=lambda m: None)
    det.local_on = False
    d = det.detect(100, 1_800_000_000, [_tr(ETH, 1800 * 10 ** 8, 3)], t_seen=0)
    assert not d.err and [h.user for h in d.hits] == [u1] and d.unpriced == [u2]
    assert _addr(net, "GNO") not in d.prices and d.prices[_addr(net, "WETH")] == 10 ** 8


# ── /stress ─────────────────────────────────────────────────────────────────────────────────────
def test_stress_counts_liquidatable_debt(tmp_path):
    net = _net(tmp_path)
    u1, u2 = "0x" + "d1" * 20, "0x" + "d2" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u1),     # HF 1.10
                       _pos(net, {"WETH": 20 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u2)])    # HF 2.20
    det = D.Detector(net, book, log=lambda m: None)
    det.ref = _ref(net, block=99)
    assert det.stress([("ETH/USD", -0.05)])["n"] == 0
    r = det.stress([("ETH/USD", -0.10)])                                       # 1800 × 10 × 0.825 = 14 850 < 15 000
    assert r["n"] == 1 and r["debt"] == 15_000 and r["prem"] == 15_000 * 0.5 * 0.05 and r["ref_block"] == 99
    assert det.stress([("ETH/USD", -0.60)])["n"] == 2
