"""28.10 — аудит GIL остальных путей:
FT     — перебор раунда Dual не в потоке ленты (on_round_async), разлок во время перебора не теряется;
SEQ-MW — выстрел Moonwell с наступившим t_send — в seq_sender сразу, fire_at его не откатывает;
HY-MW  — срочная подготовка Moonwell в окне HY, prep=wall/cpu в строке;
HL-CS  — кэш to_checksum_address; HL-LOG — фоновая запись TeeLogger."""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache.price_cache import update_price
from services import hot_prep
from workers import moonwell_shot as mws
from workers import svr_shot


# ── FT ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def _svr(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_VERIFY", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: ())
    svr_shot._shots.clear()
    svr_shot._alias.clear()
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)


def _put(added, b, hf_anchor, debt_usd):
    rec_cache.put(b, {"collateral_symbol": "cbXRP", "debt_symbol": "USDC", "lltv": 0.625,
                      "collateral_tokens": 1_000.0, "base_debt_tokens": 500.0, "hf_anchor": hf_anchor,
                      "anchor_p_coll": 1.52, "anchor_p_loan": 1.0, "debt_usd": debt_usd,
                      "liq_bonus": 0.1268, "market_id": "0xm1", "oracle": "0x" + "aa" * 20})
    aidx.set_borrower(b, ["cbXRP", "USDC"], "cbXRP")
    added.append(b)


def test_async_round_returns_placeholder_and_scans_in_thread(_svr, monkeypatch):
    update_price("cbXRP", 1.52)
    _put(_svr, "0xbig", 1.0429, 79_623)
    gate = threading.Event()
    real_scan = svr_shot.scan_candidates
    caller = threading.get_ident()
    seen = {}

    def slow_scan(syms, price):
        seen["thread"] = threading.get_ident()
        gate.wait(2)
        return real_scan(syms, price)
    monkeypatch.setattr(svr_shot, "scan_candidates", slow_scan)
    t0 = time.perf_counter()
    shot = svr_shot.on_round_async("cbXRP", 7, 1.52 * 0.95, 51347148, 10.0, "preconf")
    assert time.perf_counter() - t0 < 0.1                      # лента не ждёт перебор
    assert shot["scanning"] and shot["borrowers"] == [] and shot["n_star"] == 51347154
    assert svr_shot._shots[("cbXRP", 7)] is shot
    # второй источник того же раунда во время перебора — дедуп, не второй перебор
    assert svr_shot.on_round("cbXRP", 7, 1.52 * 0.95, 51347148, 10.0, "sealed") is None
    # разлок Atlas во время перебора помечает заготовку
    svr_shot.on_unlock("cbXRP", 7, "preconf")
    assert shot["unlocked"]
    gate.set()
    for _ in range(200):
        if not shot["scanning"]:
            break
        time.sleep(0.01)
    assert not shot["scanning"] and shot["borrowers"] == ["0xbig"]
    assert seen["thread"] != caller


def test_feed_uses_async_round(monkeypatch):
    import services.flashblocks_feed as fb
    calls = []
    monkeypatch.setattr(config, "SVR_ROUND_ASYNC", True, raising=False)
    monkeypatch.setattr(svr_shot, "enabled", lambda: True)
    monkeypatch.setattr(svr_shot, "transmit_enabled", lambda: False)
    monkeypatch.setattr(svr_shot, "on_round_async", lambda *a: calls.append(("async", a)))
    monkeypatch.setattr(svr_shot, "on_round", lambda *a: calls.append(("sync", a)))
    monkeypatch.setattr(fb, "notify_oracle_event", lambda a: None)
    agg = "0x" + "ce" * 20
    log = {"address": agg, "topics": [fb._T_ANSWER_UPDATED, hex(270_000_000_000), hex(901)],
           "blockNumber": hex(52531717), "transactionHash": "0x" + "ab" * 32}
    with fb._seen_lock:
        fb._seen.clear()
    fb._handle_answer_updated(log, {agg: "cbBTC"})
    assert [c[0] for c in calls] == ["async"]


# ── SEQ-MW ────────────────────────────────────────────────────────────────────

def _entry(t_send, status="signed"):
    return {"kind": "paid", "borrower": "0x" + "ab" * 20, "raw_tx": b"\x02" + b"\x11" * 40, "t_send": t_send,
            "status": status, "nonce": 5, "tip_wei": 10 ** 7, "tx_hash": "0x" + "cd" * 32, "t_signed": time.time(),
            "pair": {"coll_sym": "AERO", "loan_sym": "USDC", "p_loan": 1e36},
            "plan": {"est_usd": 7.7, "repay": 10 ** 6}, "hf": 0.999, "operator": type("O", (), {"address": "0x" + "01" * 20})()}


def test_direct_submits_now(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(config, "MOONWELL_DIRECT_SEND", True, raising=False)
    with patch("services.seq_sender.submit", side_effect=lambda raw, tag, lane="": sent.append((tag, lane)) or True):
        e = _entry(time.time())
        assert mws._direct(e) is True
    assert e.get("t_direct") and sent == [(f"mw_paid {e['borrower'][:10]}", "0x" + "01" * 20)]


def test_direct_respects_kill_late_and_flag(monkeypatch):
    import core.kill_switch as ks
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    with patch("services.seq_sender.submit", return_value=True) as sub:
        monkeypatch.setattr(config, "MOONWELL_DIRECT_SEND", False, raising=False)
        assert not mws._direct(_entry(time.time()))
        monkeypatch.setattr(config, "MOONWELL_DIRECT_SEND", True, raising=False)
        assert not mws._direct(_entry(time.time() - 5))           # опоздал — fire_at откатит
        assert not mws._direct(_entry(time.time(), status="released"))
        ks.KILL_EVENT.set()
        try:
            assert not mws._direct(_entry(time.time()))
        finally:
            ks.KILL_EVENT.clear()
        assert not sub.called


def test_fire_at_does_not_abort_direct_shot(monkeypatch):
    """Ушедший мимо loop выстрел (t_direct) fire_at только доотправляет, даже если формально «late»."""
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    fired = []

    async def fake_fire(raw, *a, **k):
        fired.append(raw)
    e = _entry(time.time() - 5)
    e["t_direct"] = time.time() - 5
    with patch("workers.sniper_broadcast._fire_async_coro", fake_fire), \
            patch.object(mws, "_release", side_effect=AssertionError("откат ушедшего")):
        asyncio.run(mws.fire_at(e))
    assert fired == [e["raw_tx"]] and e["status"] == "sent"


# ── HY-MW ─────────────────────────────────────────────────────────────────────

def test_urgent_submit_opens_window_and_notes_prep(monkeypatch):
    hot_prep._n, hot_prep._until = 0, 0.0
    monkeypatch.setattr(config, "MOONWELL_HOT_YIELD", True, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_HOT_YIELD", True, raising=False)
    got = {}
    done = threading.Event()

    def job(x, k=0):
        got["active"] = hot_prep.active()
        got["note"] = mws._prep_note()
        got["args"] = (x, k)
        done.set()
    mws.submit(job, 1, k=2, urgent=True)
    assert done.wait(2)
    time.sleep(0.02)
    assert got["active"] and got["args"] == (1, 2)
    assert got["note"].startswith(" prep=") and " q=" in got["note"] and "hy=" in got["note"]
    assert not hot_prep.active()                                 # окно закрыто после подготовки
    done.clear()
    mws.submit(job, 3)                                           # не срочный — без окна и без строки
    assert done.wait(2)
    assert got["note"] == "" and not got["active"]


# ── HL-CS ─────────────────────────────────────────────────────────────────────

def test_checksum_cache_same_results():
    import eth_utils
    import eth_utils.address as ea
    from core import fast_checksum
    orig_pkg, orig_mod = eth_utils.to_checksum_address, ea.to_checksum_address
    try:
        fast_checksum.install()
        f = ea.to_checksum_address
        a = "0x2edde1006e88b73b148a6ed4d90b537a42ed0e7a"
        assert f(a) == orig_mod.__wrapped__(a) if hasattr(orig_mod, "__wrapped__") else f(a) == orig_mod(a)
        assert f(a) == "0x2EdDe1006e88b73B148A6ED4D90b537A42ED0e7A"
        assert f(bytearray(bytes.fromhex(a[2:]))) == "0x2EdDe1006e88b73B148A6ED4D90b537A42ED0e7A"
        with pytest.raises(ValueError):
            f("0x123")
        assert fast_checksum.install() is False                  # повторно не оборачивает
        assert eth_utils.to_checksum_address is f
    finally:
        eth_utils.to_checksum_address, ea.to_checksum_address = orig_pkg, orig_mod


# ── HL-LOG ────────────────────────────────────────────────────────────────────

def _tee(tmp_path, monkeypatch, background):
    import sys
    from core.logger import _TeeLogger
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    return _TeeLogger(tmp_path / ("bg.log" if background else "sync.log"), background=background)


def test_background_log_matches_sync_output(tmp_path, monkeypatch):
    chunks = ["[A] one\n[B] tw", "o\n\n", "\r[C] cr\n", "[D] ", "tail\n", ""]
    sync, bg = _tee(tmp_path, monkeypatch, False), _tee(tmp_path, monkeypatch, True)
    for c in chunks:
        sync.write(c)
        bg.write(c)
    bg.drain()
    strip = lambda p: [ln.split(" | ", 1)[-1] for ln in p.read_text().split("\n")]   # noqa: E731
    assert strip(tmp_path / "bg.log") == strip(tmp_path / "sync.log")
    assert (tmp_path / "bg.log").read_text().count(" | ") == (tmp_path / "sync.log").read_text().count(" | ") == 4


def test_background_feed_gets_write_time_and_write_does_not_block(tmp_path, monkeypatch):
    bg = _tee(tmp_path, monkeypatch, True)
    got = []
    bg._fire_feed = lambda ln, t=None: got.append((ln, t))
    with bg._lock:                                   # писатель занят/заблокирован — write не ждёт
        t0 = time.time()
        bg.write("[X] fire\n")
        assert time.time() - t0 < 0.01
        bg.flush()                                   # print(flush=True) — тоже не ждёт
    bg.drain()
    assert got and got[0][0] == "[X] fire" and abs(got[0][1] - t0) < 0.05


# ── HL-OL ─────────────────────────────────────────────────────────────────────

def test_oracle_logs_runs_in_own_thread(monkeypatch):
    from workers import sniper_loop
    seen = {}

    async def fake_loop(account, addr):
        seen["thread"] = threading.current_thread().name
        seen["loop"] = asyncio.get_running_loop()

    monkeypatch.setattr(config, "ORACLE_LOGS_OWN_THREAD", True, raising=False)
    monkeypatch.setattr(sniper_loop, "oracle_logs_loop", fake_loop)

    async def main():
        hot = asyncio.get_running_loop()
        await asyncio.wait_for(sniper_loop._oracle_logs_runner(None, "0x0"), 10)
        return hot
    hot = asyncio.run(main())
    assert seen["thread"] == "oracle_logs" and seen["loop"] is not hot


def test_oracle_logs_flag_off_runs_in_hot_loop(monkeypatch):
    from workers import sniper_loop
    seen = {}

    async def fake_loop(account, addr):
        seen["thread"] = threading.current_thread().name

    monkeypatch.setattr(config, "ORACLE_LOGS_OWN_THREAD", False, raising=False)
    monkeypatch.setattr(sniper_loop, "oracle_logs_loop", fake_loop)
    asyncio.run(sniper_loop._oracle_logs_runner(None, "0x0"))
    assert seen["thread"] == threading.current_thread().name
