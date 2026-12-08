"""
03.11 — три дефекта после MT+MV (08de1f0c):

  PL — 05:32 cbZEC round 5280: разлок пришёл ОПРОСОМ getLogs раньше кадра потока; calldata metacall не записан →
       V6 «metacall не видели» → 2 гонки, хотя Liquidate Atlas по обеим целям уже был в той же выборке.
       Цель взята, если её Liquidate во флешблоке замечен после плана раунда; тело metacall — фоном по хешу.
  LR — 03:01 cbBTC round 13194: полоса V6 регистрировалась лениво в первом выстреле (nonce через 429-узел ≈7 с),
       дважды из двух нитей → регистрация под замком, один раз, прогрев при плане.
  PF — полоса выдала 147 при цепном 150: свободный nonce ниже цепного лежал в пуле, сверка при совпадении
       счётчика его не чистила.
"""
import threading
import time

import pytest

import config
import services.flashblocks_feed as fb
from cache import operator_pool as op
from workers import v6_batch as v6

B1 = "0x" + "41" * 20
B2 = "0x" + "e6" * 20


@pytest.fixture(autouse=True)
def _clean():
    with fb._meta_lock:
        fb._meta_bodies.clear()
        fb._meta_txs.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    yield
    with fb._meta_lock:
        fb._meta_bodies.clear()
        fb._meta_txs.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()


def _st(planned_at):
    return {"asset": "cbZEC", "syms": {"cbZEC"}, "round": 5280, "n_star": 10, "t_star": time.time() + 0.4,
            "ev_block": 1, "plans": [{"mid": "0xe458", "n": 2, "gate": 0, "calldata": b"", "gas": 1,
                                       "borrowers": [B1, B2]}],
            "unlocked_at": time.time(), "post": 0, "sent": [], "planned_at": planned_at}


# ── PL ────────────────────────────────────────────────────────────────────────

def test_race_skipped_when_targets_liquidated_in_flashblock_without_metacall(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(p["mid"]) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 2, raising=False)
    st = _st(time.time() - 3.0)
    fb._record_preconf_liq(B1, "morpho")
    fb._record_preconf_liq(B2, "morpho")
    assert fb.in_recent_metacall(B1) is None              # metacall не видели — как 05:32
    v6._spray(st, standing=False)
    assert sent == []
    out = capsys.readouterr().out
    assert "Liquidate во флешблоке 2" in out


def test_liquidation_before_plan_is_not_this_round(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(p["mid"]) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 1, raising=False)
    fb._record_preconf_liq(B1, "morpho")
    fb._record_preconf_liq(B2, "morpho")
    with fb._preconf_liq_lock:                             # замечены 10 с назад, план — 3 с назад
        for b in list(fb._preconf_liq):
            fb._preconf_liq[b] = (time.time() - 10.0, "morpho")
    v6._spray(_st(time.time() - 3.0), standing=False)
    assert sent == ["0xe458"]


def test_mixed_metacall_and_liquidation_skips_but_one_live_target_sends(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(p["mid"]) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 1, raising=False)
    fb.note_metacall("00" + B1[2:])
    v6._spray(_st(time.time() - 3.0), standing=False)     # B2 ни там, ни там — шлём
    assert sent == ["0xe458"]
    fb._record_preconf_liq(B2, "morpho")
    v6._spray(_st(time.time() - 3.0), standing=False)
    assert sent == ["0xe458"]


def test_poll_unlock_fetches_metacall_body_by_hash(monkeypatch):
    h = "0x" + "ab" * 32
    calls = []

    def fake_rpc_at(sess, url, method, params):
        calls.append((url, method, params))
        return {"input": "0x" + fb._METACALL_SEL + "00" + B1[2:]}

    monkeypatch.setattr(fb, "_preconf_urls", lambda: ["https://a.example", "https://b.example"])
    monkeypatch.setattr(fb, "_rpc_at", fake_rpc_at)
    fb._fetch_metacall_async(h)
    for _ in range(100):
        if fb.in_recent_metacall(B1):
            break
        time.sleep(0.01)
    assert fb.in_recent_metacall(B1) is True
    assert calls == [("https://a.example", "eth_getTransactionByHash", [h])]
    fb._fetch_metacall_async(h)                            # уже запрошен — второй раз не идём
    time.sleep(0.05)
    assert len(calls) == 1


def test_stream_noted_metacall_is_not_refetched(monkeypatch):
    h = "0x" + "cd" * 32
    monkeypatch.setattr(fb, "_rpc_at", lambda *a: pytest.fail("не должен запрашивать"))
    fb.note_metacall(B1[2:], h)
    fb._fetch_metacall_async(h.upper().replace("0X", "0x"))
    time.sleep(0.05)


def test_poll_fetch_flag_off(monkeypatch):
    monkeypatch.setattr(config, "FLASHBLOCKS_POLL_METACALL_FETCH", False, raising=False)
    monkeypatch.setattr(fb, "_rpc_at", lambda *a: pytest.fail("флаг выкл"))
    fb._fetch_metacall_async("0x" + "ef" * 32)
    time.sleep(0.05)


# ── LR ────────────────────────────────────────────────────────────────────────

class _Acct:
    address = "0x1cD78507094eD8F16221d82F3C039641f3BB9E9E"


def test_lane_registered_once_from_two_threads(monkeypatch):
    acct = _Acct()
    regs = []

    class _Ad:
        _operators = [acct]

    monkeypatch.setattr(config, "V6_LANE", acct.address, raising=False)
    monkeypatch.setattr(v6, "_lane_acct", [None])
    monkeypatch.setattr("core.adapters.registry.get_adapter", lambda name: _Ad())
    monkeypatch.setattr(op, "is_registered", lambda a: bool(regs))

    def slow_nonce(addr):
        time.sleep(0.1)
        return 150

    monkeypatch.setattr("services.receipt_collector.chain_pending_nonce", slow_nonce)
    monkeypatch.setattr(op, "register", lambda a, n: regs.append(n))
    ts = [threading.Thread(target=v6._lane) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert regs == [150]
    assert v6._lane_acct[0] is acct


# ── PF ────────────────────────────────────────────────────────────────────────

def test_purge_free_below_chain_and_release_logs(capsys):
    st = op._OperatorState(_Acct(), 150)
    st._nonce = 151
    st.release(147)
    assert "[OP_POOL] release 0x1cD78507 nonce=147 → free" in capsys.readouterr().out
    assert st.purge_free_below(150) == [147]
    assert st.allocate() == 151
