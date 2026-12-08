"""P4M (17.11): замер цены стража P4 — строка в обоих исходах, пуш только когда страж (взят Atlas) убил цепочку."""
import config
from workers import v6_batch as v6

G, A, B2, C = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20, "0x" + "dd" * 20


def test_verdict_killed():
    takers = {G: {"atlas": True, "tx": "0x1"}, A: {"atlas": False, "tx": "0x2"}, B2: {"atlas": True, "tx": "0x1"}}
    v = v6.p4_verdict(G, [G, A, B2, C], takers, set(), {A: 300.0, B2: 50.0}, landed=False)
    assert v["killed"] and v["lost"] == [A] and v["lost_usd"] == 300.0 and v["guard_atlas"]


def test_verdict_not_killed_when_landed_or_guard_alive_or_nothing_lost():
    t = {G: {"atlas": True, "tx": "0x1"}, A: {"atlas": False, "tx": "0x2"}}
    assert not v6.p4_verdict(G, [G, A], t, set(), {A: 1.0}, landed=True)["killed"]
    assert not v6.p4_verdict(G, [G, A], {A: t[A]}, set(), {A: 1.0}, landed=False)["killed"]       # страж жив
    assert not v6.p4_verdict(G, [G, A], {G: t[G]}, set(), {}, landed=False)["killed"]             # потерь нет
    assert v6.p4_verdict(G, [G, A], t, {"0x2"}, {A: 1.0}, landed=False)["lost"] == []             # взяли мы


def _st():
    return {"asset": "cbBTC", "round": 1, "p4": True, "p4_guard_target": (G, 120.0), "sent": [("0xff", "vt", 0)],
            "vt_mid": [{"borrowers": [G, A]}], "vt_plans": [{"borrowers": [C]}], "cands": [(A, {}, 0, 0, 300.0)],
            "ev_block": 100}


def test_measure_logs_both_states_and_pushes_once(monkeypatch, capsys):
    from services import liq_attribution as la
    from tg import notifier
    sent = []
    monkeypatch.setattr(v6, "_rpc", lambda *a: "0x200")
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: {G: {"atlas": True, "tx": "0x1"},
                                                                A: {"atlas": False, "tx": "0x2"}})
    monkeypatch.setattr(la, "takers_lines", lambda d, *a: ["x"])
    monkeypatch.setattr(notifier, "send_direct", lambda t: sent.append(t))
    monkeypatch.setattr(config, "V6_P4M_TG_MIN_USD", 50.0, raising=False)
    v6._stats.pop("p4m", None)
    v6._p4_measure(_st(), landed=False)
    v6._p4_measure(_st(), landed=True)
    out = capsys.readouterr().out
    assert "цепочка=не легла" in out and "СТРАЖ УБИЛ ЦЕПОЧКУ" in out and "цепочка=легла" in out
    assert len(sent) == 1 and "Страж P4" in sent[0]
    assert v6._stats["p4m"] == {"rounds": 2, "landed": 1, "killed": 1, "killed_usd": 300.0}


def test_measure_skips_non_p4(monkeypatch):
    st = _st(); st["p4"] = False
    called = []
    monkeypatch.setattr(v6, "_rpc", lambda *a: called.append(1))
    v6._p4_measure(st, landed=False)
    assert not called
