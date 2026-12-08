"""PF (фильтр перебора раунда) и PLE (ранний выход гейта по preconf-ликвидации), пролив 08.11:
перебор cbBTC 4–6.8 с вместо 0.6 → план VT6 после разлока Atlas."""
import asyncio
import random

import pytest

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from workers import morpho_gate
from workers import svr_shot

_ORC = "0x00000000000000000000000000000000000000b1"


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_PREFILTER_HF", 1.10, raising=False)
    svr_shot._oracle_feeds.clear()
    btc = (config.CHAINLINK_FEEDS["cbBTC"].lower(), 1)
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: (btc,) if o == _ORC else ())
    from workers import morpho_gate as mg
    monkeypatch.setattr(mg, "_engine_price_fn", lambda s: 1.0 if s == "USDC" else 80_000.0)
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)
    svr_shot._oracle_feeds.clear()


def _put(added, i, hf_anchor, a_coll=80_000.0):
    b = f"0x{i:040x}"
    rec_cache.put(b, {"collateral_symbol": "cbBTC", "debt_symbol": "USDC", "lltv": 0.86,
                      "collateral_tokens": 1.0, "base_debt_tokens": 1.0, "hf_anchor": hf_anchor,
                      "anchor_p_coll": a_coll, "anchor_p_loan": 1.0,
                      "debt_usd": 1000.0, "liq_bonus": 0.04, "market_id": "0xm", "oracle": _ORC})
    aidx.set_borrower(b, ["cbBTC", "USDC"], "cbBTC")
    added.append(b)
    return b


def test_prefilter_skips_far_keeps_near(_env):
    near = _put(_env, 1, 1.005)
    _put(_env, 2, 1.30)
    _put(_env, 3, 2.50)
    svr_shot.oracle_feeds(_ORC)
    c, n, markets = svr_shot.scan_candidates(["cbBTC"], 79_000.0)        # −1.25%
    assert [x[0] for x in c] == [near]
    assert svr_shot._anchor_alt_last.pf_skip == 2
    assert "0xm" in markets                                                # рынок в сверку — и у отсечённых


def test_prefilter_matches_full_scan_random(_env):
    rnd = random.Random(7)
    for i in range(400):
        _put(_env, 100 + i, rnd.uniform(0.95, 1.6), a_coll=rnd.uniform(76_000, 84_000))
    svr_shot.oracle_feeds(_ORC)
    for price in (74_000.0, 78_500.0, 80_000.0, 83_000.0):
        a, _n, _m = svr_shot.scan_candidates(["cbBTC"], price)
        b, _n2, _m2 = svr_shot.scan_candidates(["cbBTC"], price, prefilter=False)
        assert {x[0] for x in a} == {x[0] for x in b}


def test_prefilter_off_scans_all(_env, monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_PREFILTER_HF", 0.0, raising=False)
    _put(_env, 1, 2.0)
    svr_shot.oracle_feeds(_ORC)
    svr_shot.scan_candidates(["cbBTC"], 79_000.0)
    assert svr_shot._anchor_alt_last.pf_skip == 0


def test_prefilter_no_anchor_full_calc(_env):
    b = f"0x{9:040x}"
    rec_cache.put(b, {"collateral_symbol": "cbBTC", "debt_symbol": "USDC", "lltv": 0.86,
                      "collateral_tokens": 1.0, "base_debt_tokens": 70_000.0, "debt_usd": 70_000.0,
                      "liq_bonus": 0.04, "market_id": "0xm", "oracle": _ORC})
    aidx.set_borrower(b, ["cbBTC", "USDC"], "cbBTC")
    _env.append(b)
    svr_shot.oracle_feeds(_ORC)
    c, _n, _m = svr_shot.scan_candidates(["cbBTC"], 79_000.0)
    assert [x[0] for x in c] == [b]                                       # без якоря — полный расчёт


def test_prefilter_check_reports_miss(capsys, monkeypatch):
    monkeypatch.setattr(svr_shot, "scan_candidates",
                        lambda syms, p, prefilter=None: ([("0xaa", {}, 1.0, 0.99, 5.0), ("0xbb", {}, 1.0, 0.98, 3.0)], 2, {}))
    svr_shot._prefilter_check(["cbBTC"], 1.0, [("0xaa", {}, 1.0, 0.99, 5.0)], "cbBTC", 7)
    out = capsys.readouterr().out
    assert "miss=1" in out and "0xbb" in out


def test_gate_early_skip_before_hf(monkeypatch, capsys):
    from services import flashblocks_feed as fb
    monkeypatch.setattr(fb, "preconf_liquidated_age", lambda b: 0.3)
    monkeypatch.setattr(config, "MORPHO_PRECONF_EARLY_SKIP", True, raising=False)
    monkeypatch.setattr(morpho_gate, "is_executing", lambda b: False)
    monkeypatch.setattr(morpho_gate, "_get_cooldowns", lambda: {})
    monkeypatch.setattr(morpho_gate._mrec, "get", lambda b: {"collateral_symbol": "cbBTC", "debt_symbol": "USDC"})
    called = []
    monkeypatch.setattr(morpho_gate, "compute_live_hf_morpho", lambda *a, **k: called.append(1) or 0.9)
    morpho_gate._ple_logged.clear()
    args = (None, "0xdeadbeef00", None, "cbBTC", "USDC", 1.0, 0.99, 0.0, None, None, 3.0, 0.01)
    for _ in range(3):
        assert asyncio.run(morpho_gate._try_execute_morpho_impl(*args)) is False
    assert called == []                                                   # HF не считали
    assert capsys.readouterr().out.count("(early)") == 1                  # строка — раз в окно


def test_gate_early_skip_off(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_PRECONF_EARLY_SKIP", False, raising=False)
    assert morpho_gate._preconf_early_skip("0xaa", "cbBTC", "USDC", 0.99, 0.0) is False
