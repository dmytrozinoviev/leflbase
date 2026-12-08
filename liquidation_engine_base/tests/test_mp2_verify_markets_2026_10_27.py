"""MP2 (27.10): сверка раунда (verify, «Наш раунд») — только рынки, чей оракул читает фид раунда.

08.10 N*=52341841 «раунд cbBTC»: verify засчитал 25 ликвидаций, все — cbETH/USDC (оракул читает только
CBETH/USD 0xd7818272). Рынок попадал в `markets` до проверки фида; теперь — после."""
import pytest

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from workers import svr_shot

_ORC_BTC = "0x00000000000000000000000000000000000000b1"
_ORC_CBETH = "0x00000000000000000000000000000000000000e1"
_ORC_UNKNOWN = "0x00000000000000000000000000000000000000f1"


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    svr_shot._oracle_feeds.clear()
    btc = (config.CHAINLINK_FEEDS["cbBTC"].lower(), 1)
    cbeth = ("0xd7818272b9e248357d13057aab0b417af31e817d", 1)
    feeds = {_ORC_BTC: (btc,), _ORC_CBETH: (cbeth,)}
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: feeds.get(o, ()))
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)
    svr_shot._oracle_feeds.clear()


def _put(added, b, coll, mid, oracle):
    rec_cache.put(b, {"collateral_symbol": coll, "debt_symbol": "USDC", "lltv": 0.86,
                      "collateral_tokens": 1.0, "base_debt_tokens": 1.0, "hf_anchor": 1.5,
                      "debt_usd": 100.0, "liq_bonus": 0.04, "market_id": mid, "oracle": oracle})
    aidx.set_borrower(b, ["cbBTC", "USDC"], "cbBTC")      # индекс актива сводит позицию в раунд cbBTC
    added.append(b)


def test_market_not_reading_round_feed_excluded(_env):
    _put(_env, "0x00000000000000000000000000000000000000a1", "cbBTC", "0xbtcmarket", _ORC_BTC)
    _put(_env, "0x00000000000000000000000000000000000000a2", "cbETH", "0xcbethmarket", _ORC_CBETH)
    _put(_env, "0x00000000000000000000000000000000000000a3", "cbBTC", "0xunknownmarket", _ORC_UNKNOWN)
    for o in (_ORC_BTC, _ORC_CBETH):
        svr_shot.oracle_feeds(o)                          # фиды в кэше, как на проде
    _c, _n, markets = svr_shot.scan_candidates(["cbBTC"], 80_000.0)
    assert "0xbtcmarket" in markets
    assert "0xcbethmarket" not in markets                 # оракул читает только CBETH/USD
    assert "0xunknownmarket" in markets                   # фиды не прочитаны — в сверку (как раньше)
