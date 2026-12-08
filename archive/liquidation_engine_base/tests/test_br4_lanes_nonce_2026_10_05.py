"""BR4 (2026-10-05, BR0 §5.2 F2, §5.9 F11): полосы и nonce — безопасный откат/ресинк (H2), сверка с цепью,
годность полосы по балансу (G1), серия kill switch (J3)."""
import time
from pathlib import Path

import pytest

import config
import cache.operator_pool as op

ROOT = Path(__file__).resolve().parents[1]


class _Acc:
    def __init__(self, a):
        self.address = a


@pytest.fixture
def lane(monkeypatch):
    monkeypatch.setattr(op, "_registry", {})
    monkeypatch.setattr(op, "_balances", {})
    a = _Acc("0x" + "a" * 40)
    op.register(a, 14)
    return a


# ── H2: откат ──────────────────────────────────────────────────────────────────────────
def test_flag_off_reset_is_unconditional_as_before(monkeypatch, lane):
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", False)
    assert op.allocate_nonce_for(lane) == 14 and op.allocate_nonce_for(lane) == 15
    op.reset_nonce_for(lane, 14)                 # сосед с 15 в полёте
    assert op.allocate_nonce_for(lane) == 14
    assert op.allocate_nonce_for(lane) == 15     # дубль 15 — дефект, который чинит флаг


def test_safe_release_middle_slot_goes_to_free_pool(monkeypatch, lane):
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", True)
    assert [op.allocate_nonce_for(lane) for _ in range(3)] == [14, 15, 16]
    op.reset_nonce_for(lane, 14)                 # 15 и 16 в полёте
    assert op.allocate_nonce_for(lane) == 14     # дыра закрывается первой
    assert op.allocate_nonce_for(lane) == 17     # без дубля


def test_safe_release_last_slot_steps_down_through_free(monkeypatch, lane):
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", True)
    for _ in range(3):
        op.allocate_nonce_for(lane)              # 14, 15, 16
    op.reset_nonce_for(lane, 15)                 # в пул
    op.reset_nonce_for(lane, 16)                 # последний → вниз, и через свободный 15
    assert op.get_nonce_for_address(lane.address) == 15
    assert op.allocate_nonce_for(lane) == 15 and op.allocate_nonce_for(lane) == 16


# ── сверка с цепью ─────────────────────────────────────────────────────────────────────
def test_sync_up_always_down_only_when_idle(lane):
    act, before, _ = op.sync_chain_by_address(lane.address, 15, idle_sec=180)   # F2: ручная tx
    assert act == "up" and before == 14 and op.get_nonce_for_address(lane.address) == 15
    op.allocate_nonce_for(lane)                                                 # 15 выдан сейчас
    assert op.sync_chain_by_address(lane.address, 15, idle_sec=180)[0] == ""     # занята — не трогаем
    op._registry[lane.address.lower()].last_alloc_ts = time.time() - 200
    assert op.sync_chain_by_address(lane.address, 15, idle_sec=180)[0] == "down"
    assert op.get_nonce_for_address(lane.address) == 15


def _fake_chain(monkeypatch, value):
    import services.receipt_collector as rc
    monkeypatch.setattr(rc, "chain_pending_nonce", lambda addr, n_nodes=2: value)


@pytest.mark.parametrize("flag", [False, True])
def test_nonce_sync_line_in_both_states(monkeypatch, capsys, lane, flag):
    import workers.sniper_loop as sl
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", flag)
    _fake_chain(monkeypatch, 15)
    line = sl._nonce_sync_once()
    assert "[NONCE_SYNC]" in line and "mismatch=1" in line and f"flag={'on' if flag else 'off'}" in line
    assert op.get_nonce_for_address(lane.address) == (15 if flag else 14)
    _fake_chain(monkeypatch, 15 if flag else 14)
    assert "mismatch=0" in sl._nonce_sync_once()


def test_receipt_safe_resync_releases_and_raises(monkeypatch, lane):
    import services.receipt_collector as rc
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", True)
    for _ in range(2):
        op.allocate_nonce_for(lane)              # 14, 15
    item = rc.PendingTx(tx_hash="0x1", borrower="0xb", collateral_symbol="X", debt_symbol="Y",
                        expected_profit=1.0, hf=0.99, sent_at=time.time(), raw_tx=b"", nonce=15,
                        operator_address=lane.address)
    _fake_chain(monkeypatch, 15)                 # 15 не израсходован → release (последний) → 15
    rc._resync_dropped_nonce(None, item, "FAIL")
    assert op.get_nonce_for_address(lane.address) == 15
    _fake_chain(monkeypatch, 17)                 # цепь впереди (ручная tx) → вверх
    item.nonce = 15
    rc._resync_dropped_nonce(None, item, "timeout")
    assert op.get_nonce_for_address(lane.address) == 17


def test_chain_pending_nonce_takes_max_and_skips_failures(monkeypatch):
    import services.receipt_collector as rc
    import services.web3_factory as wf
    vals = {"http://a": RuntimeError("429"), "http://b": 16, "http://c": 99}

    class _Eth:
        def __init__(self, u):
            self.u = u

        def get_transaction_count(self, _a, _t):
            v = vals[self.u]
            if isinstance(v, Exception):
                raise v
            return v

    monkeypatch.setattr(rc, "_receipt_urls", lambda: ["http://a", "http://b", "http://c"])
    monkeypatch.setattr(wf, "make_w3", lambda u, timeout=None, request_kwargs=None: type("W", (), {"eth": _Eth(u)})())
    assert rc.chain_pending_nonce("0x1") == 16          # только 2 первых узла
    assert rc.chain_pending_nonce("0x1", n_nodes=3) == 99


# ── G1 ─────────────────────────────────────────────────────────────────────────────────
def test_fit_lanes(monkeypatch, lane):
    rich, empty, unknown = _Acc("0x" + "1" * 40), _Acc("0x" + "2" * 40), _Acc("0x" + "3" * 40)
    op.set_balance_wei(rich.address, 10 ** 16)
    op.set_balance_wei(empty.address, 0)
    pool = [rich, empty, unknown]
    monkeypatch.setattr(config, "LANE_BALANCE_FIT", False)
    assert op.fit_lanes(pool) == pool
    monkeypatch.setattr(config, "LANE_BALANCE_FIT", True)
    assert op.fit_lanes(pool) == [rich, unknown]
    op.set_balance_wei(empty.address, 0, ts=time.time() - 8000)   # протух → неизвестен → годен
    assert op.fit_lanes(pool) == pool
    op.set_balance_wei(rich.address, 0)
    op.set_balance_wei(empty.address, 0)
    assert op.fit_lanes([rich, empty]) == [rich, empty]           # негодны все — как было


# ── J3 ─────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("flag,expected", [(False, 3), (True, 1)])
def test_kill_streak_competitor_resets(monkeypatch, flag, expected):
    import db.database as dbm

    rows = [{"success": 0, "revert_category": "swap_oog"},
            {"success": 0, "revert_category": "competitor"},
            {"success": 0, "revert_category": "swap_oog"},
            {"success": 1, "revert_category": None}]
    seen = {}

    class _C:
        def execute(self, q, _p):
            seen["q"] = q
            return type("R", (), {"fetchall": lambda _s: rows})()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(config, "KILL_STREAK_FIX", flag)
    monkeypatch.setattr(dbm, "get_connection", lambda: _C())
    assert dbm.get_consecutive_reverts(0.0) == expected
    assert ("LIMIT 20" in seen["q"]) is (not flag)


def test_flags_default_off():
    src = (ROOT / "config.py").read_text()
    for f in ("NONCE_SAFE_RESYNC", "LANE_BALANCE_FIT", "KILL_STREAK_FIX"):
        assert f'os.getenv("{f}", "0")' in src
