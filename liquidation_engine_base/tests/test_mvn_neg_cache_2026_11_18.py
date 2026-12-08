"""MVN (18.11): mw_vt.scan — кэш только отрицательного ответа по отпечатку квот пар."""
from unittest.mock import patch

import config
from workers import mw_vt


def _pairs(repay=1_000_000, redeem=2_000_000):
    return [{"m_loan": "0xL", "m_coll": "0xC", "quote": {"repay": repay, "redeem": redeem}}]


def _reset():
    mw_vt._neg.clear()
    mw_vt._neg_stats.update(hit=0, put=0)


def test_neg_hit_same_quotes_and_miss_on_change():
    _reset()
    with patch.object(config, "MW_VT_NEG_TTL_SEC", 60.0):
        k = mw_vt._neg_key("0xB", "0xAgg", _pairs(), 1.0)
        assert not mw_vt._neg_hit(k)
        mw_vt._neg_put(k)
        assert mw_vt._neg_hit(mw_vt._neg_key("0xb", "0xagg", _pairs(repay=1_010_000), 1.0))   # +1% — та же корзина
        assert not mw_vt._neg_hit(mw_vt._neg_key("0xB", "0xAgg", _pairs(redeem=3_000_000), 1.0))  # квота сменилась
        assert not mw_vt._neg_hit(mw_vt._neg_key("0xB", "0xAgg", _pairs(), 0.5))                 # порог $ сменился
        assert not mw_vt._neg_hit(mw_vt._neg_key("0xB", "0xOther", _pairs(), 1.0))               # другая обёртка


def test_neg_ttl_expiry():
    _reset()
    t = [100.0]
    with patch.object(config, "MW_VT_NEG_TTL_SEC", 60.0), patch.object(mw_vt.time, "monotonic", lambda: t[0]):
        k = mw_vt._neg_key("0xB", "0xAgg", _pairs(), 1.0)
        mw_vt._neg_put(k)
        t[0] += 59
        assert mw_vt._neg_hit(k)
        t[0] += 2
        assert not mw_vt._neg_hit(k)


def test_ttl_zero_disables():
    _reset()
    with patch.object(config, "MW_VT_NEG_TTL_SEC", 0.0):
        assert mw_vt._neg_key("0xB", "0xAgg", _pairs(), 1.0) is None


def test_pairs_without_quote_not_keyed():
    _reset()
    with patch.object(config, "MW_VT_NEG_TTL_SEC", 60.0):
        assert mw_vt._neg_key("0xB", "0xAgg", [{"m_loan": "a"}], 1.0) is None


def test_status_line_has_neg_cache():
    assert "neg_cache hit=" in mw_vt.status_line()
