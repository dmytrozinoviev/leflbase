"""VTH/VTCA/VTCF/VTU/VTM (09.11 ревью, cbXRP 2398): VTS2 — головой цепочки VT6; отмена «всё или ничего» с потолком
от приза; полоса свободна по счётчику цепи сразу; нет продления после разлока; пуш о пропуске раунда."""
import time

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import AGG, _Acct, _cycle_env, _st, env  # noqa: F401  (фикстура)
from test_vts2_2026_11_07 import _vts2_plan, vts2_cfg  # noqa: F401  (фикстура)
from test_vtc2_vtp3_2026_11_08 import _holder


def _st_2398():
    st = _st(plans=0)
    st["prize"] = 31_488.0
    st["vt_singles"], st["vt_dust"] = [], []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_154_400, "pair": "cbXRP", "prize": 266.0, "n": 11,
                       "extra_preds": [vt.pred_block(">=", 1)]}]
    st["vt_mid"] = [{"calldata": b"\x0a", "gas": 2_164_000, "pair": "cbXRP", "prize": 3871.0, "n": 8,
                     "extra_preds": [vt.pred_block(">=", 2)]}]
    st["vt_prize"] = 266.0
    st["vt_vts2"] = _vts2_plan(prize=18_679.0, gas=1_348_000)
    return st


def test_vts2_is_head_of_chain(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2100.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.16272e18))
    monkeypatch.setattr(config, "V6_VTS2_HEAD", True, raising=False)
    _Acct.signed.clear()
    st = _st_2398()
    assert v6._vt_start(st) == "sent"
    data = [tx["data"] for tx in _Acct.signed]
    nonces = [tx["nonce"] for tx in _Acct.signed]
    assert data[0] == b"\x22" * 8                                           # VTS2 — первый nonce
    assert nonces == sorted(nonces)
    assert any(p["type"] == "storage" for p in env["sent"][0])              # со своим условием на долг цели №2
    # опорная ставка продления — первая не-VTS2 (VTS2 заменой не продлевается)
    assert st["vt_tip_ref"] == _Acct.signed[1]["maxPriorityFeePerGas"]


def test_vts2_last_when_head_off(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2100.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.16272e18))
    monkeypatch.setattr(config, "V6_VTS2_HEAD", False, raising=False)
    _Acct.signed.clear()
    assert v6._vt_start(_st_2398()) == "sent"
    assert _Acct.signed[-1]["data"] == b"\x22" * 8


def test_cancel_all_or_nothing(env, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2100.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(config, "V6_VT_CANCEL_MAX_USD", 5.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.0, raising=False)
    v6._vt_active.clear()
    h = _holder(tip=int(30e9))
    h["entries"][1].update(tip0=int(108e9), tip_sent=int(108e9), max_fee=int(216e9))   # VTS2 108 gwei: ≈$6
    v6._vt_active[_Acct.address.lower()] = h
    _Acct.signed.clear()
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    assert _Acct.signed == []                                               # ни одной отмены не ушло
    assert not h["ctx"]["cancel_requested"]                                 # держатель продолжает
    assert "vt cancel skip" in capsys.readouterr().out
    v6._vt_active.clear()


def test_cancel_cap_grows_with_prize(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2100.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(v6, "_lane_busy", lambda a: False)
    monkeypatch.setattr(config, "V6_VT_CANCEL_MAX_USD", 5.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.005, raising=False)   # $50k → $250
    v6._vt_active.clear()
    h = _holder(tip=int(108e9))
    v6._vt_active[_Acct.address.lower()] = h
    _Acct.signed.clear()
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is True
    assert [t["nonce"] for t in _Acct.signed] == [50, 51]
    v6._vt_active.clear()


def test_finish_drops_pending_before_settle(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 30)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 52)
    seen = []

    def slow_settle(addr, nonces):
        seen.append(v6._lane_busy(_Acct.address))                           # к сверке полоса уже свободна
        return list(nonces), [], True
    monkeypatch.setattr(vt, "settle", slow_settle)
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: None)
    entries = [{"nonce": 50, "hs": ["0xa"], "landed": False}, {"nonce": 51, "hs": ["0xb"], "landed": False}]
    v6._vt_pending.clear()
    for e in entries:
        v6._vt_pending[e["hs"][0]] = {"nonce": e["nonce"], "lane": _Acct.address.lower()}
    v6._vt_finish(_st(), _Acct(), entries, {"cancel_requested": True, "ub_last": 1065})
    assert seen == [False]


def test_no_renew_after_unlock(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "V6_VT_RELEASE_AFTER_UNLOCK_SEC", 0.3, raising=False)
    monkeypatch.setattr(config, "V6_VT_UNLOCK_WAIT_SEC", 0.0, raising=False)
    st, calls = _cycle_env(monkeypatch, [1061, 1061, 1061, 1061, 1061, 1061, 1061, 1061])  # в окне продления
    st["unlocked_at"] = time.time()
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.1e18), "use": 0.9, "t_placed": time.time()}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert calls == [] and ctx.get("released") and "vt release" in capsys.readouterr().out


def test_miss_alert_sends_tg(env, monkeypatch, capsys):
    from services import liq_attribution as la
    from tg import notifier
    sent = []
    monkeypatch.setattr(notifier, "send_direct", lambda t: sent.append(t))
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: hex(1200))
    b1, b2, b3 = "0x" + "01" * 20, "0x" + "02" * 20, "0x" + "03" * 20
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: {
        b1: {"atlas": True, "tx": "0xa", "idx": 3},
        b2: {"atlas": False, "tx": "0xb", "idx": 6, "sender": "0x92389da4", "tip_gwei": 103.0},
        b3: {"atlas": False, "tx": "0xc", "idx": 19, "sender": "0x2d7252c4", "tip_gwei": 0.1}})
    st = _st()
    st.update(prize=31_488.0, ev_block=1100, sent=[("0xmine", "vt", 0.0)],
              cands=[(b1, {}, 1, 1, 8050.0), (b2, {}, 1, 1, 1271.0), (b3, {}, 1, 1, 7289.0)])
    v6._miss_alert(st, 4)
    assert len(sent) == 1 and "Пропуск" in sent[0] and "8,560" in sent[0]
    assert "[V6] MISS" in capsys.readouterr().out


def test_miss_alert_quiet_when_atlas_took_all(env, monkeypatch):
    from services import liq_attribution as la
    from tg import notifier
    sent = []
    monkeypatch.setattr(notifier, "send_direct", lambda t: sent.append(t))
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: hex(1200))
    b1 = "0x" + "01" * 20
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: {b1: {"atlas": True, "tx": "0xa", "idx": 3}})
    st = _st()
    st.update(prize=4_428.0, ev_block=1100, sent=[], cands=[(b1, {}, 1, 1, 4428.0)])
    v6._miss_alert(st, 0)
    assert sent == []
