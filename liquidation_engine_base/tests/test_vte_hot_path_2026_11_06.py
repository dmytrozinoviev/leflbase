"""VTE (06.11, cbXRP 2300 блок 53774050): пачку VT6 поставили на 25 мс позже metacall Atlas → N+2 вхолостую.
Горячий путь без RPC (кэш hotVars/баланса, полосы — на старте), пачка до полного плана, после разлока — не ставим."""
import time

import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import AGG, _Acct, _st, env  # noqa: F401  (фикстура)


def test_vt_not_sent_after_unlock_seen(env):
    st = _st(plans=2)
    st["unlocked_at"] = time.time() - 0.025              # разлок увиден за 25 мс до постановки (2300)
    assert v6._vt_start(st) == "skip"                    # не fallback: гонка N+2 тоже пустая
    assert env["sent"] == [] and env["nonces"]["next"] == 50
    assert v6._stats["skips"].get("vt_after_unlock", 0) >= 1


def test_vt_uses_hot_cache_without_rpc(env, monkeypatch):
    def boom(agg, url=None):
        raise AssertionError("RPC в горячем пути")
    monkeypatch.setattr(vt, "read_dual_hot", boom)
    v6._hot_cache[AGG.lower()] = (12070, 11974, time.time() - 100)
    assert v6._vt_start(_st(plans=1)) == "sent"
    assert env["sent"][0][0] == vt.unlock_predicate(AGG, 12071)   # порог — раунд плана, не устаревший кэш


def test_vt_hot_cache_far_from_round_reads_chain(env, monkeypatch):
    calls = []
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (calls.append(agg) or (12071, 11974)))
    v6._hot_cache[AGG.lower()] = (9000, 8999, time.time())          # раскладка/агрегатор не сходится с раундом
    assert v6._vt_start(_st(plans=1)) == "sent"
    assert calls == [AGG]
    assert v6._hot_cache[AGG.lower()][0] == 12071                  # проверенное — в кэш


def test_lane_balance_cache_and_dirty(monkeypatch):
    v6._bal_cache.clear()
    v6._bal_dirty.clear()
    fetched = []
    monkeypatch.setattr(v6, "_fetch_balance_wei", lambda a: fetched.append(a) or 7)
    v6._bal_cache["0xaa"] = (5, time.time())
    assert v6._lane_balance_wei("0xAA") == 5 and fetched == []
    v6.mark_balance_dirty("0xAA")
    assert v6._lane_balance_wei("0xAA") == 7 and fetched == ["0xAA"]
    v6._bal_cache["0xaa"] = (5, time.time() - 10_000)              # старше потолка — с цепи
    v6._bal_dirty.clear()
    assert v6._lane_balance_wei("0xAA") == 7


def test_on_round_places_vt_before_full_plan(monkeypatch):
    order = []
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(config, "V6_SIBLING_DEDUP", False, raising=False)
    monkeypatch.setattr(config, "V6_VT_MID_MAX_ITEMS", 0, raising=False)    # VTM2 — свой тест
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "standing_enabled", lambda: False)
    monkeypatch.setattr(v6, "select", lambda cands, skip, n: {"m": cands})
    monkeypatch.setattr(v6, "_skip_top", lambda: 0)

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        n = len(groups["m"])
        order.append(("build", n))
        return [{"calldata": b"\x01", "gas": 100_000 * n, "pair": "X/USDC", "mid": "m" * 10, "n": n, "gate": False,
                 "legs": 1}]
    monkeypatch.setattr(v6, "_build_plans", build)
    monkeypatch.setattr(v6, "_vt_start", lambda st: order.append(("vt", len(st["plans"]))) or "sent")
    monkeypatch.setattr(v6, "_arm_summary", lambda st: order.append(("summary", len(st["plans"]))))
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_applied_oracle_price", lambda a, max_age_s=0: 1.0)
    cands = [(f"0x{i:040x}", {}, 0.99, 0.99, p) for i, p in enumerate([5000.0, 900.0, 20.0, 10.0])]
    shot = {"asset": "cbXRP", "round": 2301, "n_star": 100, "t_star": time.time() + 30, "price": 1.0,
            "ev_block": 0}
    v6._on_round(shot, cands)
    assert order[0] == ("build", 2)                     # остатки Atlas (< $100)
    assert order[1] == ("vt", 0)                        # пачка ушла до полного плана
    assert order[2] == ("build", 4)
    assert order[3] == ("summary", 1)                   # сводка видит полный план
    assert v6._rounds[("cbXRP", 2301)]["vt"] == "sent"


def test_lane_keeper_registers_and_caches(monkeypatch):
    v6._bal_cache.clear()
    v6._hot_cache.clear()
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct()])
    monkeypatch.setattr(v6, "_fetch_balance_wei",
                        lambda a: v6._bal_cache.__setitem__(a.lower(), (11, time.time())) or 11)
    from services import chainlink_aggregators as ca
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: {AGG: "WETH"})
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (12071, 12070))

    class Stop(Exception):
        pass

    def stop(s):
        raise Stop()
    monkeypatch.setattr(v6.time, "sleep", stop)
    with pytest.raises(Stop):
        v6.lane_keeper()
    assert v6._bal_cache[_Acct.address.lower()][0] == 11
    assert v6._hot_vars(AGG, 12071)[:2] == (12071, 12070)


def test_vt_placed_reports_stages(env, capsys):
    st = _st(plans=1)
    st["t_vt_call"] = time.perf_counter()
    assert v6._vt_start(st) == "sent"
    out = capsys.readouterr().out
    assert "этапы:" in out and "подпись=" in out and "send=" in out
