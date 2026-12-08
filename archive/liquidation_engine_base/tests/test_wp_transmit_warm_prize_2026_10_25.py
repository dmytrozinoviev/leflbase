"""WP (BR21, 25.10): прогрев transmit — сверх ближайших к HF=1 добираем крупные призы в досягаемости раунда."""
import config
from cache import morpho_asset_index, morpho_record_cache
from services import morpho_positions_fetcher
from workers import svr_shot

# borrower → (hf_model, debt_usd); бонус 7.4% у всех
BOOK = {
    "0xdust1": (1.0003, 10.0), "0xdust2": (1.0005, 12.0), "0xdust3": (1.0008, 8.0),
    "0xbig": (1.0093, 30775.0), "0xmid": (1.0083, 502.0), "0xfar": (1.0150, 9000.0),
    "0xtiny": (1.0060, 20.0),
}


def _setup(monkeypatch, warm_max=2, prize_max=0):
    monkeypatch.setattr(config, "SVR_TRANSMIT_WARM_HF", 1.02, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_WARM_MAX", warm_max, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_WARM_PRIZE_MAX", prize_max, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_WARM_PRIZE_HF", 1.012, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_WARM_PRIZE_MIN_USD", 5.0, raising=False)
    monkeypatch.setattr(morpho_asset_index, "borrowers_for", lambda a: list(BOOK))
    monkeypatch.setattr(morpho_record_cache, "get",
                        lambda b: {"borrower": b, "oracle": "0xo", "debt_usd": BOOK[b][1], "liq_bonus": 0.074})
    monkeypatch.setattr(svr_shot, "feed_exponent", lambda o, syms, fetch=False: {"cbETH": 1})
    monkeypatch.setattr(morpho_positions_fetcher, "compute_live_hf_morpho", lambda rec, fn: BOOK[rec["borrower"]][0])


def test_default_off_keeps_nearest_only(monkeypatch):
    _setup(monkeypatch, warm_max=2, prize_max=0)
    cands, _ = svr_shot._warm_candidates("cbETH")
    assert [c[1] for c in cands] == ["0xdust1", "0xdust2"]


def test_prize_extra_takes_big_targets_within_reach(monkeypatch):
    _setup(monkeypatch, warm_max=2, prize_max=2)
    cands, _ = svr_shot._warm_candidates("cbETH")
    # ближайшие 2 + два крупнейших приза с HF < 1.012; 0xfar (HF 1.015) вне досягаемости, 0xtiny < $5 приза
    assert [c[1] for c in cands] == ["0xdust1", "0xdust2", "0xbig", "0xmid"]


def test_prize_extra_skips_small_prizes(monkeypatch):
    _setup(monkeypatch, warm_max=2, prize_max=5)
    cands, _ = svr_shot._warm_candidates("cbETH")
    assert "0xtiny" not in [c[1] for c in cands] and "0xfar" not in [c[1] for c in cands]
