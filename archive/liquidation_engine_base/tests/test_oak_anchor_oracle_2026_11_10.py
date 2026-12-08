"""OAK (10.11): якорь модели HF Morpho — oracle.price() рынка из того же чтения, что hf_anchor.

Прод 10.11 14:24 cbBTC раунд 15024 (N*=55651587): книга 0x749b14B3 hf_round=1.0000, цепь 1.0010
(цена 73,614.0107, p_liq 73,539.50) → пачка V6 легла пустой ($18.56). hf_anchor снят при цене
73,693.95 (раунд 15023, HF 1.0021), а anchor_p_coll = 73,770.38 (раунд 15022).
"""

import pytest

import config
from services import morpho_positions_fetcher as mpf
from services.morpho_positions_fetcher import compute_live_hf_morpho, _oracle_px_norm
from workers import svr_shot

ORACLE_CBBTC_USDC = "0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9"
ORACLE_BTC_ETH = "0x00000000000000000000000000000000000b0b00"
ORACLE_VAULT = "0x0000000000000000000000000000000000000a17"


@pytest.fixture(autouse=True)
def _feeds(monkeypatch):
    cl = config.CHAINLINK_FEEDS
    monkeypatch.setattr(svr_shot, "_oracle_feeds", {
        ORACLE_CBBTC_USDC.lower(): ((str(cl["cbBTC"]).lower(), 1),),
        ORACLE_BTC_ETH.lower(): ((str(cl["cbBTC"]).lower(), 1), (str(cl["WETH"]).lower(), -1)),
        ORACLE_VAULT.lower(): ((str(cl["cbBTC"]).lower(), 1),),
    })
    monkeypatch.setattr(mpf, "_basis_stats", {})
    monkeypatch.setattr(svr_shot, "_warm_oracles", lambda o: None)
    monkeypatch.setattr(mpf, "_warm_last", {})
    monkeypatch.setattr(config, "MORPHO_HF_ORACLE_BASIS", True, raising=False)


def _rec(oracle, hf, a_coll, a_loan, ox, coll="cbBTC", loan="USDC"):
    return {"collateral_symbol": coll, "debt_symbol": loan, "collateral_tokens": 0.40929,
            "base_debt_tokens": 25885.0, "lltv": 0.86, "oracle": oracle, "market_id": "9103c3b4e8",
            "hf_anchor": hf, "anchor_p_coll": a_coll, "anchor_p_loan": a_loan, "anchor_oracle_px": ox}


def test_replay_cbbtc_15024_on(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73770.38, 1.0, 73693.95)
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73693.95, rel=1e-9)
    assert hf > 1.0009                       # цепь 1.0010 — не цель
    line = mpf.basis_drain_line()
    assert "oak=1 skew≥5bps=1" in line and "oak_flag=on" in line and "max=+0.104%" in line


def test_replay_cbbtc_15024_off_is_old(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", False, raising=False)
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73770.38, 1.0, 73693.95)
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73770.38, rel=1e-9)   # 0.99998 — фантом
    assert hf < 1.0
    assert "oak=1" in mpf.basis_drain_line()     # тень и при off


def test_consistent_anchor_unchanged(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73693.95, 1.0, 73693.95)
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73693.95, rel=1e-9)


def test_two_feed_pair(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    # анкер движка BTC 73770/ETH 2070 (устарел), оракул скана 73693.95/2070
    rec = _rec(ORACLE_BTC_ETH, 1.01, 73770.38, 2070.0, 73693.95 / 2070.0, loan="WETH")
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0, "WETH": 2060.0}.get)
    assert hf == pytest.approx(1.01 * (73614.0 / 2060.0) / (73693.95 / 2070.0), rel=1e-9)


def test_far_anchor_falls_back(monkeypatch):
    """Хранилище/чужой базис: якорь движка в 5% от оракула — как было."""
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    rec = _rec(ORACLE_VAULT, 1.02, 73693.95, 1.0, 73693.95 * 1.05)
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.02 * 73614.0 / 73693.95, rel=1e-9)
    assert "far=1" in mpf.basis_drain_line()


def test_no_oracle_px_old_records(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73770.38, 1.0, 0.0)
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73770.38, rel=1e-9)


def test_oracle_px_norm_cbbtc_usdc():
    # cbBTC 8 dec, USDC 6 dec: price = 73614 × 1e36 × 1e6 / 1e8
    raw = 73614 * 10 ** 36 * 10 ** 6 // 10 ** 8
    assert _oracle_px_norm(raw, 8, 6) == pytest.approx(73614.0, rel=1e-12)


# ── OAK2: USDC/USD вне CHAINLINK_FEEDS (WETH/USDC 0xfea2d58c — legacy до 10.11) ──
ORACLE_WETH_USDC = "0xfea2d58cefcb9fcb597723c6bae66ffe4193afe4"
USDC_USD_FEED = "0x7e860098f58bbfc8648a4311b374b1d669a2bc6b"
ORACLE_LST = "0x4756c26e01e61c7c2f86b10f4316e179db8f9425"


def _weth_feeds(monkeypatch):
    cl = config.CHAINLINK_FEEDS
    feeds = dict(svr_shot._oracle_feeds)
    feeds[ORACLE_WETH_USDC] = ((str(cl["WETH"]).lower(), 1), (USDC_USD_FEED, -1))
    feeds[ORACLE_LST] = (("0x868a501e68f3d1e89cfc0d22f6b22e8dabce5f04", 1), (str(cl["WETH"]).lower(), 1),
                         (USDC_USD_FEED, -1))
    monkeypatch.setattr(svr_shot, "_oracle_feeds", feeds)


def test_weth_usdc_now_oak(monkeypatch):
    _weth_feeds(monkeypatch)
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", True, raising=False)
    rec = _rec(ORACLE_WETH_USDC, 1.003, 2080.0, 1.0, 2070.0 / 0.9999, coll="WETH")
    hf = compute_live_hf_morpho(rec, {"WETH": 2060.0, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.003 * 2060.0 / (2070.0 / 0.9999), rel=1e-9)
    assert "oak=1" in mpf.basis_drain_line()


def test_weth_usdc_without_stable_map_is_legacy(monkeypatch):
    _weth_feeds(monkeypatch)
    monkeypatch.setattr(config, "MORPHO_STABLE_USD_FEEDS", "", raising=False)
    rec = _rec(ORACLE_WETH_USDC, 1.003, 2080.0, 1.0, 2070.0, coll="WETH")
    hf = compute_live_hf_morpho(rec, {"WETH": 2060.0, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.003 * 2060.0 / 2080.0, rel=1e-9)
    assert "legacy=1" in mpf.basis_drain_line()


def test_lst_usdc_stays_legacy(monkeypatch):
    _weth_feeds(monkeypatch)
    rec = _rec(ORACLE_LST, 1.01, 2500.0, 1.0, 2490.0, coll="cbETH")
    compute_live_hf_morpho(rec, {"cbETH": 2480.0, "USDC": 1.0}.get)
    line = mpf.basis_drain_line()
    assert "legacy=1" in line and "oak=0" in line


# ── OAK3: якорь по каждому фиду (ответ фида в том же блоке) ─────────────────────
HYPE_FEED = "0xedb56c5de751ed3182dda337f7d9ab33cf091dca"
XRP_STD_FEED = "0xf35059fb4471333f81e4f39fa40260ff53dc340b"
CBETH_RATE = "0x868a501e68f3d1e89cfc0d22f6b22e8dabce5f04"
O_HYPE, O_XRP = "0x" + "c1" * 20, "0x" + "c2" * 20


def _oak3(monkeypatch, on=True):
    cl = config.CHAINLINK_FEEDS
    feeds = dict(svr_shot._oracle_feeds)
    feeds[ORACLE_LST] = ((CBETH_RATE, 1), (str(cl["WETH"]).lower(), 1), (USDC_USD_FEED, -1))
    feeds[O_HYPE] = ((HYPE_FEED, 1), (USDC_USD_FEED, -1))
    feeds[O_XRP] = ((XRP_STD_FEED, 1), (USDC_USD_FEED, -1))
    monkeypatch.setattr(svr_shot, "_oracle_feeds", feeds)
    monkeypatch.setattr(config, "MORPHO_ANCHOR_FEEDS", on, raising=False)


def test_oak3_replay_cbbtc_15024(monkeypatch):
    _oak3(monkeypatch)
    f = str(config.CHAINLINK_FEEDS["cbBTC"]).lower()
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73770.38, 1.0, 73693.95)
    rec["anchor_feed_px"] = {f: 73693.95}
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73693.95, rel=1e-9)
    line = mpf.basis_drain_line()
    assert "oak3=1 skew≥5bps=1" in line and "max=+0.104%" in line


def test_oak3_lst_usdc_composite(monkeypatch):
    """cbETH/USDC: курс cbETH-ETH × ETH/USD ÷ USDC/USD — HF двигает только WETH движка."""
    _oak3(monkeypatch)
    w = str(config.CHAINLINK_FEEDS["WETH"]).lower()
    rec = _rec(ORACLE_LST, 1.01, 2500.0, 1.0, 0.0, coll="cbETH")
    rec["anchor_feed_px"] = {CBETH_RATE: 1.1437, w: 2080.0, USDC_USD_FEED: 0.99975}
    hf = compute_live_hf_morpho(rec, {"cbETH": 2400.0, "WETH": 2060.0, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.01 * 2060.0 / 2080.0, rel=1e-9)
    assert "oak3=1" in mpf.basis_drain_line()


def test_oak3_alias_hype(monkeypatch):
    _oak3(monkeypatch)
    rec = _rec(O_HYPE, 1.02, 74.0, 1.0, 0.0, coll="cbHYPE")
    rec["anchor_feed_px"] = {HYPE_FEED: 73.9, USDC_USD_FEED: 0.99975}
    hf = compute_live_hf_morpho(rec, {"cbHYPE": 72.0, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.02 * 72.0 / 73.9, rel=1e-9)


def test_oak3_unmapped_falls_back(monkeypatch):
    _oak3(monkeypatch)
    rec = _rec(O_XRP, 1.02, 1.06, 1.0, 0.0, coll="cbXRP")
    rec["anchor_feed_px"] = {XRP_STD_FEED: 1.0633, USDC_USD_FEED: 0.99975}
    hf = compute_live_hf_morpho(rec, {"cbXRP": 1.05, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.02 * 1.05 / 1.06, rel=1e-9)      # legacy USD-якорь
    assert "unmapped=1" in mpf.basis_drain_line()


def test_oak3_far_guard(monkeypatch):
    _oak3(monkeypatch)
    f = str(config.CHAINLINK_FEEDS["cbBTC"]).lower()
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73693.95 * 1.05, 1.0, 0.0)
    rec["anchor_feed_px"] = {f: 73693.95}
    compute_live_hf_morpho(rec, {"cbBTC": 73614.0, "USDC": 1.0}.get)
    assert "far=1" in mpf.basis_drain_line().split("oak3=")[1]


def test_oak3_off(monkeypatch):
    _oak3(monkeypatch, on=False)
    monkeypatch.setattr(config, "MORPHO_ANCHOR_ORACLE", False, raising=False)
    f = str(config.CHAINLINK_FEEDS["cbBTC"]).lower()
    rec = _rec(ORACLE_CBBTC_USDC, 1.0021, 73770.38, 1.0, 73693.95)
    rec["anchor_feed_px"] = {f: 73693.95}
    hf = compute_live_hf_morpho(rec, {"cbBTC": 73614.0107, "USDC": 1.0}.get)
    assert hf == pytest.approx(1.0021 * 73614.0107 / 73770.38, rel=1e-9)
