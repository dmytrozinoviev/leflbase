"""LPR (21.11): полоса LEFT занята мелким раундом — снять держателя (правила главной полосы) и поставить свою цепочку."""
import pytest

import config
from workers import v6_batch as v6

LANE = "0xedbd00e52545161e682f92bf1d0c81355f533c19"


class _Acct:
    address = "0xEdbd00e52545161E682f92bF1d0C81355F533c19"


@pytest.fixture
def env(monkeypatch):
    import core.kill_switch as ks
    monkeypatch.setattr(ks.KILL_EVENT, "is_set", lambda: False)
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(v6, "_left_lane", lambda: _Acct())
    monkeypatch.setattr(v6, "_arm_summary", lambda st: None)
    started = []
    monkeypatch.setattr(v6, "_vt_start_on", lambda sl, acct: started.append(sl) or "sent")
    monkeypatch.setattr(v6, "_vt_pending", {("cbXRP", 3036): {"lane": LANE}})
    monkeypatch.setattr(v6, "_vt_reserved", set())
    monkeypatch.setattr(v6, "_rounds", {})
    return started


def _st():
    return {"asset": "tBTC", "round": 19292, "vt_left": [{"calldata": b"x", "prize": 653.0}, {"calldata": b"y", "prize": 145.0}]}


def test_off_skips_as_before(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_PREEMPT", False, raising=False)
    called = []
    monkeypatch.setattr(v6, "_vt_cancel_for", lambda st, lanes: called.append(st) or True)
    assert v6._vt_left_start(_st()) == "skip"
    assert called == [] and env == []


def test_preempt_frees_lane_and_places(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_PREEMPT", True, raising=False)
    seen = []

    def cancel(st, lanes):
        seen.append((st["prize"], lanes[0].address))
        v6._vt_pending.clear()              # держатель снят — счётчик цепи прошёл его nonce
        return True
    monkeypatch.setattr(v6, "_vt_cancel_for", cancel)
    assert v6._vt_left_start(_st()) == "sent"
    assert seen == [(798.0, _Acct.address)]
    assert len(env) == 1 and LANE not in v6._vt_reserved


def test_preempt_refused_skips(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_PREEMPT", True, raising=False)
    monkeypatch.setattr(v6, "_vt_cancel_for", lambda st, lanes: False)   # держатель не в RATIO раз мельче / дорого
    assert v6._vt_left_start(_st()) == "skip"
    assert env == []


# ── L1T: одна одиночка на раунд ─────────────────────────────────────────────

def _lp(prize, edge=None, n=1):
    return {"prize": prize, "n": n, "route_edge_usd": edge, "calldata": b"z"}


def test_top_off_keeps_chain(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_MAX_TXS", 0, raising=False)
    ps = [_lp(3000, 50), _lp(900, 400)]
    assert v6.left_top(ps) == ps


def test_top_one_by_exit_after_atlas(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_MAX_TXS", 1, raising=False)
    big_bad, mid_good, small = _lp(18_557, -300), _lp(3_198, 900), _lp(1_000, None)
    # крупнейшая по оракулу, но после продажи Atlas DEX в минусе (ночь 04:04) — вон; лучшая по выходу — 3.2k
    assert v6.left_top([big_bad, mid_good, small], "cbBTC", 19326) == [mid_good]


def test_top_falls_back_to_prize_without_edge(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_MAX_TXS", 1, raising=False)
    a, b = _lp(500, None), _lp(1500, None)
    assert v6.left_top([a, b]) == [b]
    assert v6.left_top([_lp(500, 0.0)]) == []
