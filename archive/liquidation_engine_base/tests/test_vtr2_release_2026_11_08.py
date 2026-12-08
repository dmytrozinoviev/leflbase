"""VTR2/VTW3 (08.11 пролив 21:55–21:57): полоса VT6 не держится до N*+10 после разлока; VTS2 со слабой полосы не ставится."""
import time

import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import AGG, _Acct, _cycle_env, _st, env  # noqa: F401  (фикстура)
from test_vts2_2026_11_07 import _vts2_plan, vts2_cfg  # noqa: F401


def _ctx():
    return {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
            "bal": int(0.0046e18), "use": 0.9}


def test_cycle_stops_renewing_after_unlock(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_RELEASE_AFTER_UNLOCK_SEC", 1.0, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1067, 1100, 1140, 1161])
    st["unlocked_at"] = time.time() - 2.0
    ctx = _ctx()
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert calls == []                                  # ни продления, ни N*
    assert ctx["released"] is True and ctx["ub_last"] == 1065


def test_cycle_waits_release_delay(env, monkeypatch):
    # разлок только что: ждём V6_VT_RELEASE_AFTER_UNLOCK_SEC — в первый проход ещё не выходим
    monkeypatch.setattr(config, "V6_VT_RELEASE_AFTER_UNLOCK_SEC", 3600.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR", False, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1067, 1161])
    st["unlocked_at"] = time.time()
    ctx = _ctx()
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    # VTU (09.11): после разлока продления нет (было: renew до release) — окно истекло → полоса свободна
    assert calls == []
    assert ctx.get("released")


def test_cycle_release_off_keeps_old_behavior(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_RELEASE_AFTER_UNLOCK_SEC", 0.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR", False, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1067, 1161])
    st["unlocked_at"] = time.time() - 5
    ctx = _ctx()
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert not ctx.get("released") and calls[0][0] == "renew"


def test_finish_waits_only_last_window_when_released(env, monkeypatch):
    from cache import operator_pool as op
    from services import base_time as bt
    from services import validity_tx as vt
    waited = []
    monkeypatch.setattr(bt, "t", lambda n: waited.append(n) or time.time() - 10)

    def rpc(url, method, params):
        return hex(1070) if method == "eth_blockNumber" else None
    monkeypatch.setattr(v6, "_rpc", rpc)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    v6._vt_finish(_st(), _Acct(), [{"nonce": 50, "hs": ["0xa1"], "landed": False}],
                  {"released": True, "ub_last": 1065})
    assert set(waited) == {1065}                        # не N*+10 = 1160 (VTC2: опрос и ожидание — то же окно)
    assert resets == [50]                               # голова 1070 > 1065 — истёкшая, откат


def test_vts2_weak_lane_not_placed(env, vts2_cfg, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_WEAK_SKIP", True, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.00387e18))   # 0xEdbd 08.11
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 13_000.0
    st["vt_singles"], st["vt_plans"], st["vt_dust"], st["vt_prize"] = [], [], [], 0.0
    st["vt_vts2"] = _vts2_plan(prize=6_344.0, gas=1_782_000)
    assert v6._vt_start(st) == "skip"
    assert _Acct.signed == [] and v6._vt_pending == {}
    assert "vts2 skip" in capsys.readouterr().out


def test_vts2_strong_lane_still_placed(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_WEAK_SKIP", True, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(2e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 13_000.0
    st["vt_singles"], st["vt_plans"], st["vt_dust"], st["vt_prize"] = [], [], [], 0.0
    st["vt_vts2"] = _vts2_plan(prize=2_000.0, gas=1_782_000)
    assert v6._vt_start(st) == "sent"
    assert [tx["data"] for tx in _Acct.signed] == [b"\x22" * 8]
