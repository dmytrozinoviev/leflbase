"""VTQ — главная полоса под крупные раунды; VTF2 — потолок газа (base + tip) от приза. 08.11."""
import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import EXTRA, _Acct, _st, env  # noqa: F401  (фикстура)

MAIN = _Acct.address.lower()


def _two_lanes(monkeypatch, bal_main=int(0.2e18), bal_extra=int(0.2e18)):
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct(), _Acct(EXTRA)])
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 5000.0, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: bal_extra if a.lower() == EXTRA.lower() else bal_main)


def test_small_round_goes_extra_first(env, monkeypatch):
    _two_lanes(monkeypatch)
    st = _st(plans=1)
    st["prize"] = 300.0
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][1]["lane"] == EXTRA.lower()


def test_big_round_goes_main(env, monkeypatch):
    _two_lanes(monkeypatch)
    st = _st(plans=1)
    st["prize"] = 50_000.0
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][1]["lane"] == MAIN


def test_small_round_falls_back_to_main_when_extra_empty(env, monkeypatch, capsys):
    _two_lanes(monkeypatch, bal_extra=int(1e9))          # запасная пустая — не держит газ
    st = _st(plans=1)
    st["prize"] = 300.0
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][1]["lane"] == MAIN
    assert "пробую следующую" in capsys.readouterr().out


def test_reserve_off_main_first(env, monkeypatch):
    _two_lanes(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 0.0, raising=False)
    st = _st(plans=1)
    st["prize"] = 300.0
    assert v6._vt_start(st) == "sent"
    assert env["watch"][-1][1]["lane"] == MAIN


def _price(monkeypatch, eth=2000.0):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: eth)


def test_spend_cap_value(monkeypatch):
    _price(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SPEND_PCT", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SPEND_GAS_FRAC", 0.6, raising=False)
    cap = v6.spend_cap_wei({"prize": 100.0, "gas": 1_000_000})
    assert abs(cap / 1e9 - 41.67) < 0.05                  # $50 / 2000 = 0.025 ETH на 600k газа
    monkeypatch.setattr(config, "V6_VT_SPEND_PCT", 0.0, raising=False)
    assert v6.spend_cap_wei({"prize": 100.0, "gas": 1_000_000}) == 0
    assert v6.spend_cap_wei({"gas": 1_000_000}) == 0


def test_sign_send_caps_max_fee_and_tip(env, monkeypatch):
    _price(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SPEND_PCT", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SPEND_GAS_FRAC", 0.6, raising=False)
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0, raising=False)
    _Acct.signed.clear()
    e = {"nonce": 50, "plan": {"calldata": b"\x01" * 8, "gas": 1_000_000, "prize": 100.0}, "kind": "tail"}
    ok, _h = v6._vt_sign_send(_Acct(), e, [], int(60e9), int(20e9))   # base 20 → maxFee 140 без потолка
    tx = _Acct.signed[-1]
    assert ok and tx["maxFeePerGas"] <= int(41.7e9)
    assert tx["maxPriorityFeePerGas"] <= tx["maxFeePerGas"]


def test_sign_send_no_cap_when_cheap(env, monkeypatch):
    _price(monkeypatch)
    monkeypatch.setattr(config, "V6_VT_SPEND_PCT", 0.5, raising=False)
    _Acct.signed.clear()
    e = {"nonce": 50, "plan": {"calldata": b"\x01" * 8, "gas": 1_000_000, "prize": 1000.0}, "kind": "tail"}
    v6._vt_sign_send(_Acct(), e, [], int(5e9), int(1e8))
    tx = _Acct.signed[-1]
    assert tx["maxPriorityFeePerGas"] == int(5e9)          # потолок не мешает обычной ставке
