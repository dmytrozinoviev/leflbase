"""
SIB (30.10) — фантомные «Наш раунд» tBTC 12596–12599 (13:31–13:35 UTC, приз $9.6–46k, 0 ликвидаций).

cbBTC и tBTC читают один агрегатор 0xe5ec87a3. agg_to_asset оставлял последний символ перебора
frozenset (порядок меняется от рестарта к рестарту): с 06:48 — tBTC. «Впереди» ставилось обоим
соседям, а «применено» писалось только tBTC → cbBTC держал якорь $78.3k с пре-сида 09:00, и при
MORPHO_ANCHOR_APPLIED=1 HF cbBTC/USDC занижен на 1.2–1.5% (книга 0.996, цепь 1.008–1.014).
"""
import pytest

import config
from cache import price_cache as pc
from services import morpho_positions_fetcher as fetcher
from workers import svr_apply_scheduler as sched

_AGG = "0xe5ec87a3"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(sched, "_agg_siblings", {_AGG: ["cbBTC", "tBTC"]})
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", True, raising=False)
    monkeypatch.setattr(pc, "_applied_oracle_price", {})


def test_applied_written_to_all_siblings_under_feed():
    pc.set_applied_oracle_price("cbBTC", 78328.66)           # пре-сид 09:00
    sched._set_applied("tBTC", 77158.21)                      # APPLIED раунда 12596
    assert pc.get_applied_oracle_price("cbBTC", max_age_s=60) == pytest.approx(77158.21)
    assert pc.get_applied_oracle_price("tBTC", max_age_s=60) == pytest.approx(77158.21)


def test_without_feed_only_the_asset(monkeypatch):
    # AaveOracle.getAssetPrice — цена по токену, соседям её не переносим
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", False, raising=False)
    pc.set_applied_oracle_price("cbBTC", 78328.66)
    sched._set_applied("tBTC", 77158.21)
    assert pc.get_applied_oracle_price("cbBTC", max_age_s=60) == pytest.approx(78328.66)


def test_lone_asset_unchanged():
    sched._set_applied("WETH", 2226.37)
    assert pc.get_applied_oracle_price("WETH", max_age_s=60) == pytest.approx(2226.37)


def test_cbbtc_anchor_follows_tbtc_round(monkeypatch):
    """Якорь cbBTC в окне transmit→apply — цена применённого раунда, а не пре-сида."""
    monkeypatch.setattr(config, "MORPHO_ANCHOR_APPLIED", True, raising=False)
    monkeypatch.setattr(fetcher, "anchor_price_usd", lambda s: 76994.29)   # кэш: раунд 12597 передан
    monkeypatch.setattr(pc, "svr_ahead", lambda s, max_age_s=120.0, now=None: 12597)
    pc.set_applied_oracle_price("cbBTC", 78328.66)
    sched._set_applied("tBTC", 77158.21)
    p_anchor, p_alt = fetcher.anchor_prices("cbBTC")
    fetcher.anchor_drain_line()                               # счётчик тени — не в соседние тесты
    assert p_anchor == pytest.approx(77158.21)
    assert p_alt == pytest.approx(76994.29)


def _preconf_unlock(monkeypatch, wins: dict):
    """on_preconf_unlock без побочных путей: окна по символу, выстрелы и Morpho — заглушки."""
    import time
    from workers import svr_shot
    now = time.time()
    monkeypatch.setattr(sched, "get_apply_window",
                        lambda s: (now + 5, wins[s][0], wins[s][1]) if s in wins else None)
    monkeypatch.setattr(sched, "set_apply_window", lambda *a, **k: None)
    monkeypatch.setattr(sched, "_wake_morpho", lambda *a, **k: None)
    monkeypatch.setattr(svr_shot, "on_unlock", lambda *a, **k: [])
    monkeypatch.setattr(pc, "_svr_unlock_landed", {})
    sched.on_preconf_unlock("cbBTC", 53298519, "0x8638995057")
    return {s: pc.get_svr_unlock_landed(s, 60.0) for s in ("cbBTC", "tBTC")}


def test_sib2_unlock_mult_shared_by_feed(monkeypatch):
    """SIB2 (18:53, round 12705): окно только у tBTC → cbBTC тоже получает множитель раунда."""
    pc.set_applied_oracle_price("tBTC", 76453.4936)
    got = _preconf_unlock(monkeypatch, {"tBTC": (76216.42, 12705)})
    assert got["tBTC"][2] == pytest.approx(76216.42 / 76453.4936)
    assert got["cbBTC"][2] == pytest.approx(76216.42 / 76453.4936)
    assert got["cbBTC"][1] == 53298519


def test_sib2_without_feed_mult_not_shared(monkeypatch):
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", False, raising=False)
    pc.set_applied_oracle_price("tBTC", 76453.4936)
    got = _preconf_unlock(monkeypatch, {"tBTC": (76216.42, 12705)})
    assert got["tBTC"][2] == pytest.approx(76216.42 / 76453.4936)
    assert got["cbBTC"][2] == 0.0
