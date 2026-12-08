"""VTC2 (полоса свободна по счётчику цепи + отмена по требованию) и VTP3 (park раунда без разлока, заход в N*), 08.11."""
import time

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import AGG, EXTRA, _Acct, _cycle_env, _st, env  # noqa: F401  (фикстура)


def test_finish_frees_lane_when_chain_passed(env, monkeypatch, capsys):
    from cache import operator_pool as op
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 30)          # окно ещё 30 с
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 52)              # 50, 51 уже на цепи
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: None)
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    t0 = time.time()
    v6._vt_finish(_st(), _Acct(), [{"nonce": 50, "hs": ["0xa"], "landed": False},
                                   {"nonce": 51, "hs": ["0xb"], "landed": False}],
                  {"released": True, "ub_last": 1065})
    assert time.time() - t0 < 2.0                                    # не ждали окно
    assert resets == [] and "vt free" in capsys.readouterr().out


def test_cycle_parks_without_unlock(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "V6_VT_UNLOCK_WAIT_SEC", 5.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_PARK_MIN_BLOCKS", 30, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1005])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9, "t_placed": time.time() - 6}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert ctx.get("parked") and calls == [] and "vt park" in capsys.readouterr().out


def test_cycle_no_park_near_nstar(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_UNLOCK_WAIT_SEC", 5.0, raising=False)
    st, calls = _cycle_env(monkeypatch, [1120, 1140, 1161])            # N*=1150: до N* < lead + 30
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1165, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9, "t_placed": time.time() - 6}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert not ctx.get("parked") and [c[0] for c in calls] == ["nstar"]


def test_park_off(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_UNLOCK_WAIT_SEC", 0.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR", False, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1067, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9, "t_placed": time.time() - 60}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert not ctx.get("parked")


def _holder(prize=300.0, released=True, tip=int(10e9)):
    st = _st()
    st["prize"] = prize
    entries = [{"nonce": 50, "hs": ["0xh1"], "landed": False, "tip0": tip, "tip_sent": tip, "max_fee": tip * 2},
               {"nonce": 51, "hs": ["0xh2"], "landed": False, "tip0": tip, "tip_sent": tip, "max_fee": tip * 2}]
    ctx = {"released": released}
    return {"st": st, "acct": _Acct(), "entries": entries, "ctx": ctx}


def test_cancel_for_replaces_live_nonces(env, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(v6, "_lane_busy", lambda a: False)
    h = _holder()
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = h
    _Acct.signed.clear()
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is True
    txs = _Acct.signed[-2:]
    assert [t["nonce"] for t in txs] == [50, 51]
    assert all(t["to"] == _Acct.address and t["gas"] == 21_000 for t in txs)
    assert all(t["maxPriorityFeePerGas"] > int(10e9) * 1.2 for t in txs)
    assert len(env["sent"][-1]) == 1 and env["sent"][-1][0]["type"] == "block_number"   # отмена — только условие блока
    assert h["ctx"]["cancel_requested"] and "vt cancel" in capsys.readouterr().out
    v6._vt_active.clear()


def test_cancel_skips_bigger_holder_or_active(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_PREEMPT_SMALL", False, raising=False)   # базовое правило VTC2 (без VTQ2)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = _holder(prize=90_000.0)
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is False                 # держатель дороже
    v6._vt_active[_Acct.address.lower()] = _holder(released=False)   # держатель ещё ждёт разлока
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    v6._vt_active.clear()


def test_cancel_skips_expensive(env, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(config, "V6_VT_CANCEL_MAX_USD", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.0, raising=False)   # VTCA: потолок без доли приза
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = _holder(tip=int(300e9))   # 21k × 375 gwei ≈ $15.8
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    assert "vt cancel skip" in capsys.readouterr().out
    v6._vt_active.clear()


def test_reenter_places_nstar_direct(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 1)
    st = _st(plans=1)
    st["prize"] = 50_000.0
    v6._vt_nstar_reenter(st)
    assert st["vt_nstar_direct"]
    assert env["sent"][-1] == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)]
    assert env["watch"][-1][1]["mode"] == "nstar"


def test_reenter_skips_after_unlock(env, monkeypatch, capsys):
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() + 0.3)
    st = _st(plans=1)
    st["unlocked_at"] = time.time()
    v6._vt_nstar_reenter(st)
    assert env["sent"] == [] and "разлок пришёл после park" in capsys.readouterr().out


def test_start_uses_cancel_when_all_busy(env, monkeypatch):
    calls = []

    def fake_cancel(st, lanes):
        calls.append(1)
        v6._vt_pending.clear()                                         # отмена освободила полосу
        return True
    monkeypatch.setattr(v6, "_vt_cancel_for", fake_cancel)
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    st = _st(plans=1)
    st["prize"] = 50_000.0
    assert v6._vt_start(st) == "sent" and calls == [1]


def test_big_round_preempts_small_waiting_holder(env, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 5000.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_PREEMPT_SMALL", True, raising=False)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(v6, "_lane_busy", lambda a: False)
    v6._vt_active.clear()
    h = _holder(prize=300.0, released=False)                         # мелкий, ещё ждёт разлока
    v6._vt_active[_Acct.address.lower()] = h
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is True
    assert h["ctx"]["cancel_requested"]
    v6._vt_active.clear()


def test_no_preempt_big_waiting_holder_or_small_new(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 5000.0, raising=False)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = _holder(prize=12_000.0, released=False)  # P3: 50k < 5 × 12k
    st = _st()
    st["prize"] = 50_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    v6._vt_active[_Acct.address.lower()] = _holder(prize=300.0, released=False)
    st["prize"] = 1_000.0                                                           # новый — не крупный
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    v6._vt_active.clear()


def test_cycle_yields_on_cancel(env, monkeypatch, capsys):
    st, calls = _cycle_env(monkeypatch, [1000, 1061, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9, "cancel_requested": True, "cancel_sent": True}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert calls == [] and "vt yield" in capsys.readouterr().out


def test_p3_preempt_ratio_incl_nstar_holder(env, monkeypatch):
    """P3 (пик 08.11): cbADA $1.1k в режиме N* держит полосу — cbXRP $94.9k его снимает (≥ 5×)."""
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(config, "V6_VT_PREEMPT_RATIO", 5.0, raising=False)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    monkeypatch.setattr(v6, "_lane_busy", lambda a: False)
    v6._vt_active.clear()
    h = _holder(prize=1_100.0, released=False)
    h["ctx"]["mode"] = "nstar"
    v6._vt_active[_Acct.address.lower()] = h
    st = _st()
    st["prize"] = 94_900.0
    assert v6._vt_cancel_for(st, [_Acct()]) is True
    v6._vt_active.clear()
    h2 = _holder(prize=5_100.0, released=False)                       # $13k не в 5 раз больше $5.1k
    v6._vt_active[_Acct.address.lower()] = h2
    st["prize"] = 13_000.0
    assert v6._vt_cancel_for(st, [_Acct()]) is False
    h3 = _holder(prize=30.0, released=False)                          # $4.9k снимает $30 (было нельзя: < $5k)
    v6._vt_active[_Acct.address.lower()] = h3
    st["prize"] = 4_900.0
    assert v6._vt_cancel_for(st, [_Acct()]) is True
    v6._vt_active.clear()
