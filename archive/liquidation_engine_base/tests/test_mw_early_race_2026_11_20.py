"""MW-E1/E2 (20.11): ранняя отправка ocr2 под потолок цены Skipped в N*−1; ноги ocr2 по ставке гонки."""
import config
from workers import moonwell_shot as shot


def _cfg(mp, sec=0.2, cap=3.0, gas=500000):
    mp.setattr(config, "MOONWELL_OCR2_EARLY_SEC", sec)
    mp.setattr(config, "MOONWELL_EARLY_MAX_SKIP_USD", cap)
    mp.setattr(config, "MOONWELL_SKIP_GAS", gas)


def test_early_when_skip_cheap(monkeypatch):
    _cfg(monkeypatch)
    # AERO 20.11: 3.084 gwei, база 0.0084, ETH $1718 → 500k газа ≈ $2.66 ≤ $3
    sec, usd = shot.early_shift("ocr2", int(3.084e9), int(0.0084e9), 1718.0)
    assert sec == 0.2 and 2.6 < usd < 2.7


def test_no_early_when_skip_expensive(monkeypatch):
    _cfg(monkeypatch)
    # крупная цель: 20 gwei → ≈$17 за посадку в N*−1 — прежний сдвиг
    sec, usd = shot.early_shift("ocr2", int(20e9), int(0.0084e9), 1718.0)
    assert sec == 0.0 and usd > 3


def test_no_early_other_kinds_or_off_or_no_eth(monkeypatch):
    _cfg(monkeypatch)
    assert shot.early_shift("paid", int(1e9), 0, 1718.0)[0] == 0.0
    assert shot.early_shift("reactive", int(1e9), 0, 1718.0)[0] == 0.0
    assert shot.early_shift("ocr2", int(1e9), 0, 0.0)[0] == 0.0
    _cfg(monkeypatch, sec=0.0)
    assert shot.early_shift("ocr2", int(1e9), 0, 1718.0)[0] == 0.0


def test_ocr2_tip_pct(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_TIP_PROFIT_PCT", 0.7)
    assert shot._ocr2_tip_pct() == 0.7
    monkeypatch.setattr(config, "MOONWELL_TIP_PROFIT_PCT", None)
    monkeypatch.setattr(config, "GAS_TIP_PROFIT_PCT", 0.15)
    assert shot._ocr2_tip_pct() == 0.15


def test_race_legs_prefers_lighter_plan(monkeypatch):
    pl = {"legs": [1, 2, 3, 4], "gas": 2310000, "est_usd": 17.19, "redeem": 1}
    alt = {"legs": [1, 2], "gas": 1400000, "est_usd": 16.5, "redeem": 1}
    monkeypatch.setattr(shot, "plan", lambda *a, **k: alt)
    monkeypatch.setattr(shot, "_eth_usd", lambda m: 1718.0)
    out = shot.race_legs(pl, {"coll_sym": "AERO", "loan_sym": "USDC"}, {}, pct=0.7, tag="MW_SHOT",
                         borrower="0xe30646c5")
    assert out is alt
    # потеря оценки больше 10% — остаёмся на исходном
    monkeypatch.setattr(shot, "plan", lambda *a, **k: {**alt, "est_usd": 15.0})
    assert shot.race_legs(pl, {}, {}, pct=0.7, max_loss=0.10) is pl
