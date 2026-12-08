"""BR8 (BR0 §5.8, F8, 05.10): модельный HF Morpho — по фидам, которые читает оракул рынка.

Прод 05.10 10:12: `onchain HF≥1 → skip 0x10c53e75 wstETH/WETH (hf_model=0.9991, hf_onchain=1.0002)`.
Оракул рынка 6aa81f51 (0xaE10cbdA) читает один фид — «wstETH-ETH Exchange Rate» 0xa669e527,
ETH/USD в нём нет; модель двигала якорь отношением USD-цен движка wstETH/WETH.
"""

import pytest

import config
from services import morpho_positions_fetcher as mpf
from services.morpho_positions_fetcher import compute_live_hf_morpho
from workers import svr_shot

WSTETH_RATE_FEED = "0xa669e5272e60f78299f4824495ce01a3923f4380"   # wstETH-ETH Exchange Rate
WEETH_RATE_FEED = "0x35e9d7001819ea3b39da906ae6b06a62cfe2c181"    # weETH / eETH Exchange Rate
ORACLE_WSTETH = "0xaE10cbdAa587646246c8253E4532A002EE4fa7A4"
ORACLE_WEETH = "0xcE629400c6AEdb64f087CAC40Ae6a382AEEef490"
ORACLE_XRP = "0x00000000000000000000000000000000000a11ce"
ORACLE_BTC_ETH = "0x00000000000000000000000000000000000b0b00"


@pytest.fixture(autouse=True)
def _feeds(monkeypatch):
    cl = config.CHAINLINK_FEEDS
    monkeypatch.setattr(svr_shot, "_oracle_feeds", {
        ORACLE_WSTETH.lower(): ((WSTETH_RATE_FEED, 1),),
        ORACLE_WEETH.lower(): ((WEETH_RATE_FEED, 1),),
        # cbXRP/USDC: BASE_FEED_1 = XRP/USD движка
        ORACLE_XRP.lower(): ((str(cl["cbXRP"]).lower(), 1),),
        # гипотетический cbBTC/WETH: база — фид движка cbBTC, котировка — ETH/USD движка
        ORACLE_BTC_ETH.lower(): ((str(cl["cbBTC"]).lower(), 1), (str(cl["WETH"]).lower(), -1)),
    })
    monkeypatch.setattr(mpf, "_basis_stats", {})
    warmed = []
    monkeypatch.setattr(svr_shot, "_warm_oracles", lambda o: warmed.extend(o))
    monkeypatch.setattr(mpf, "_warm_last", {})
    return warmed


def _rec(coll, loan, oracle, hf, a_coll, a_loan, mid="6aa81f51dfc955df"):
    return {"collateral_symbol": coll, "debt_symbol": loan, "collateral_tokens": 1.0,
            "base_debt_tokens": 1.0, "lltv": 0.965, "oracle": oracle, "market_id": mid,
            "hf_anchor": hf, "anchor_p_coll": a_coll, "anchor_p_loan": a_loan}


def _flag(monkeypatch, on):
    monkeypatch.setattr(config, "MORPHO_HF_ORACLE_BASIS", on, raising=False)


# ── реплей фантома ──────────────────────────────────────────────────────────────
def test_phantom_wsteth_weth_replay_off_is_old_model(monkeypatch):
    """Флаг off: модель — как была (0.9991 при ончейн 1.0002), тень видит фантом."""
    _flag(monkeypatch, False)
    rec = _rec("wstETH", "WETH", ORACLE_WSTETH, 1.0002, 3383.24, 2716.29)
    # композит wstETH отстал от WETH на 0.11%
    hf = compute_live_hf_morpho(rec, {"wstETH": 3383.24, "WETH": 2716.29 * 1.0011}.get)
    assert hf == pytest.approx(1.0002 / 1.0011, rel=1e-9)
    assert hf < 1.0
    line = mpf.basis_drain_line()
    assert "rate=1" in line and "usd_only=1 [6aa81f51df:1]" in line and "flag=off" in line


def test_phantom_wsteth_weth_on_holds_anchor(monkeypatch):
    """Флаг on: оракул на курсе обмена → USD-тики HF не двигают, остаётся ончейн-якорь."""
    _flag(monkeypatch, True)
    rec = _rec("wstETH", "WETH", ORACLE_WSTETH, 1.0002, 3383.24, 2716.29)
    for prices in ({"wstETH": 3383.24, "WETH": 2716.29 * 1.0011},
                   {"wstETH": 3383.24 * 0.95, "WETH": 2716.29},
                   {"wstETH": 3000.0, "WETH": 2500.0}):
        assert compute_live_hf_morpho(rec, prices.get) == pytest.approx(1.0002)
    assert "flag=on" in mpf.basis_drain_line()


def test_weeth_weth_same_class(monkeypatch):
    _flag(monkeypatch, True)
    rec = _rec("weETH", "WETH", ORACLE_WEETH, 1.0011, 3001.6, 2716.3, mid="78d11c0394")
    assert compute_live_hf_morpho(rec, {"weETH": 3001.6, "WETH": 2730.0}.get) == pytest.approx(1.0011)


def test_rate_pair_below_one_on_chain_stays_below(monkeypatch):
    """Якорь < 1 (скан нашёл ликвидируемую) — модель по-прежнему < 1: флаг не глушит цель."""
    _flag(monkeypatch, True)
    rec = _rec("wstETH", "WETH", ORACLE_WSTETH, 0.9985, 3383.24, 2716.29)
    assert compute_live_hf_morpho(rec, {"wstETH": 3400.0, "WETH": 2716.29}.get) == pytest.approx(0.9985)


# ── рынки на USD-фидах движка: то же, что старая модель ───────────────────────────
def test_usd_feed_market_equals_old_model(monkeypatch):
    _flag(monkeypatch, True)
    rec = _rec("cbXRP", "USDC", ORACLE_XRP, 1.02, 1.50, 1.0, mid="d4a903dc6d")
    assert compute_live_hf_morpho(rec, {"cbXRP": 1.47, "USDC": 1.0}.get) == pytest.approx(1.02 * 0.98)
    rec2 = _rec("cbBTC", "WETH", ORACLE_BTC_ETH, 1.03, 85000.0, 2700.0, mid="bbbbbbbbbb")
    p = {"cbBTC": 85000.0 * 0.97, "WETH": 2700.0 * 1.01}
    hf_on = compute_live_hf_morpho(rec2, p.get)
    _flag(monkeypatch, False)
    hf_off = compute_live_hf_morpho(rec2, p.get)
    assert hf_on == pytest.approx(hf_off, rel=1e-12) == pytest.approx(1.03 * 0.97 / 1.01)
    assert "feeds=" in mpf.basis_drain_line()


# ── «как было»: фиды не распознаны / не прочитаны / оракула нет ──────────────────
def test_unmapped_volatile_oracle_falls_back(monkeypatch):
    """Оракул читает фид, которого движок не знает, а пара не LST/WETH — не глушить (глухота
    хуже фантома), считать как было."""
    _flag(monkeypatch, True)
    svr_shot._oracle_feeds["0x" + "c" * 40] = (("0x" + "d" * 40, 1),)
    rec = _rec("cbBTC", "USDC", "0x" + "c" * 40, 1.01, 85000.0, 1.0)
    assert compute_live_hf_morpho(rec, {"cbBTC": 84000.0, "USDC": 1.0}.get) == pytest.approx(1.01 * 84000 / 85000)
    assert "legacy=1" in mpf.basis_drain_line()


def test_unknown_feeds_fall_back_and_warm_only_when_on(monkeypatch, _feeds):
    rec = _rec("wstETH", "WETH", "0x" + "e" * 40, 1.0002, 3383.24, 2716.29)
    p = {"wstETH": 3383.24, "WETH": 2716.29 * 1.0011}.get
    _flag(monkeypatch, False)
    assert compute_live_hf_morpho(rec, p) < 1.0
    assert _feeds == []                                  # off — без RPC
    _flag(monkeypatch, True)
    assert compute_live_hf_morpho(rec, p) < 1.0          # ещё не прочитаны → как было
    compute_live_hf_morpho(rec, p)
    assert _feeds == ["0x" + "e" * 40]                   # дочитка — одна на 60 с


def test_no_oracle_or_no_anchor_is_old_model(monkeypatch):
    _flag(monkeypatch, True)
    rec = _rec("wstETH", "WETH", ORACLE_WSTETH, 1.0002, 3383.24, 2716.29)
    rec.pop("oracle")
    assert compute_live_hf_morpho(rec, {"wstETH": 3383.24, "WETH": 2719.28}.get) < 1.0
    rec2 = _rec("wstETH", "WETH", ORACLE_WSTETH, 0.0, 0.0, 0.0)
    assert compute_live_hf_morpho(rec2, {"wstETH": 3700.0, "WETH": 3000.0}.get) == pytest.approx(
        3700.0 * 0.965 / 3000.0)


def test_market_params_oracle_is_used(monkeypatch):
    _flag(monkeypatch, True)
    rec = _rec("wstETH", "WETH", None, 1.0002, 3383.24, 2716.29)
    rec["market_params"] = {"oracle": ORACLE_WSTETH}
    assert compute_live_hf_morpho(rec, {"wstETH": 3383.24, "WETH": 2719.28}.get) == pytest.approx(1.0002)


def test_drain_line_empty_when_idle():
    assert mpf.basis_drain_line() is None


def test_svr_shot_round_on_rate_market_gives_no_candidate(monkeypatch):
    """Раунд WETH/USD по рынку на курсе: выстрел по времени (173782b7) уже отсекал его по
    feed_exponent; модель с флагом приходит к тому же — HF по раунду = якорь."""
    _flag(monkeypatch, True)
    rec = _rec("wstETH", "WETH", ORACLE_WSTETH, 1.0011, 3383.24, 2716.29)
    fn_round = {"wstETH": 3383.24, "WETH": 2716.29 * 1.003}.get     # раунд ETH +0.3%
    assert compute_live_hf_morpho(rec, fn_round) == pytest.approx(1.0011)
    assert svr_shot.feed_exponent(ORACLE_WSTETH, ["WETH"], fetch=False) == 0
