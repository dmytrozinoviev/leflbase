"""BR7 (2026-10-05, BR0 §5.7 F7): применение цены SVR — по фиду и номеру блока, не по AaveOracle.

Факты прода и цепи:
• AAVE_ORACLE_ADDRESS — адрес AaveOracle Арбитрума, на Base кода нет → `applied_fired 0` из 2 232 раундов,
  `baseline=$0.00` в каждой строке `scheduled`, warm и тесное окно ходили в пустой адрес;
• будильник Morpho по cutoff — ts(N*)−2.00 с (p50, 34 раунда 05.10), а confirm с 05.10 читает `latest`, где
  новая цена видна с ts(N*)+0.3 с (BR2a-1);
• прокси фида переключается на новый раунд ровно в N* (11/11 раундов без разлока 05.10), разлок Atlas — в ev+1.
Флаг SVR_APPLIED_BY_FEED off — поведение прежнее; vs_N* и wake_early/wake_ok — в обоих состояниях."""
from __future__ import annotations

import time

import pytest

import config
import workers.svr_apply_scheduler as sch

EV_BLK, EV_TS = 51347148, 1789483643          # замер 15.09: transmit → цена Morpho сменилась в 51347154
N_STAR, T_STAR = 51347154, 1789483655


class _Eth:
    def __init__(self, rid: int, ans: int, phase: int = 2):
        self.rid, self.ans, self.phase, self.calls = rid, ans, phase, []

    def call(self, tx, *a):
        self.calls.append(tx)
        if self.ans is None:
            raise RuntimeError("429 Too Many Requests")
        return ((self.phase << 64) | self.rid).to_bytes(32, "big") + self.ans.to_bytes(32, "big") + bytes(96)


class _W3:
    def __init__(self, rid=100, ans=150_000_000, phase=2):
        self.eth = _Eth(rid, ans, phase)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in list(sch._stats):
        sch._stats[k] = 0
    sch._applied_lag_ms.clear()
    sch._morpho_woken.clear()
    monkeypatch.setattr(sch, "_MORPHO_ACTIVE", True, raising=False)
    monkeypatch.setattr(config, "SVR_MORPHO_WAKE", True, raising=False)
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", False, raising=False)
    monkeypatch.setattr(config, "SVR_APPLY_LATEST_LAG_SEC", 0.3, raising=False)
    monkeypatch.setattr(config, "SVR_APPLY_DETECT_LEAD_SEC", 0.3, raising=False)
    monkeypatch.setattr(sch, "notify_oracle_event", lambda s: None)
    monkeypatch.setattr(sch, "notify_update", lambda s: None)
    monkeypatch.setattr(sch._svr_shot, "on_round", lambda *a: None)
    yield


def test_flag_defaults_off_and_config_oracle_is_not_on_base():
    """Дефолт «как было». Адрес — Арбитрума (на Base 0 байт кода, проверено 05.10); AaveOracle Base — 0x2Cc0…"""
    import os
    assert os.getenv("SVR_APPLIED_BY_FEED") is None            # в .env прода строки нет до шага включения
    assert config.AAVE_ORACLE_ADDRESS.lower() == "0xb56c2f0b653b2e0b10c9b928c8580ac5df02c7c7"


# ── чтение фида ──────────────────────────────────────────────────────────────

def test_feed_answer_strips_phase_and_scales():
    w3 = _W3(rid=6742, ans=272505630732)
    assert sch._get_feed_answer(w3, "WETH") == (6742, 2725.05630732)
    assert w3.eth.calls[0]["data"] == "0xfeaf968c"
    assert w3.eth.calls[0]["to"].lower() == config.CHAINLINK_FEEDS["WETH"].lower()


def test_feed_answer_rpc_failure_is_none_not_a_verdict():
    assert sch._get_feed_answer(_W3(ans=None), "WETH") is None
    assert sch._get_feed_answer(_W3(), "НЕТ_ФИДА") is None


def test_is_applied_by_round_not_price(monkeypatch):
    """Соседние раунды с равной ценой: по цене применение не видно, по номеру раунда — видно."""
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", True)
    p = {"round": 101, "baseline": 1.5}
    assert sch._is_applied(_W3(rid=100, ans=150_000_000), "", "WETH", "0xt", p) == (False, 1.5)
    assert sch._is_applied(_W3(rid=101, ans=150_000_000), "", "WETH", "0xt", p) == (True, 1.5)
    assert sch._is_applied(_W3(rid=102), "", "WETH", "0xt", p)[0] is True
    assert sch._is_applied(_W3(ans=None), "", "WETH", "0xt", p) == (False, None)
    # раунд неизвестен (разлок без AnswerUpdated) — по смене цены, baseline нет — применён
    assert sch._is_applied(_W3(rid=1, ans=150_000_000), "", "WETH", "0xt", {"round": 0, "baseline": 1.5})[0] is False
    assert sch._is_applied(_W3(rid=1), "", "WETH", "0xt", {"round": 0, "baseline": None})[0] is True


def test_is_applied_off_reads_aave_oracle_as_before(monkeypatch):
    seen = []
    monkeypatch.setattr(sch, "_get_applied_price", lambda w3, o, t: seen.append((o, t)) or None)
    assert sch._is_applied(_W3(), "0xoracle", "WETH", "0xtok", {"round": 5}) == (False, None)
    assert seen == [("0xoracle", "0xtok")]


# ── регистрация раунда ───────────────────────────────────────────────────────

def _answer_log(rnd=77, price=1.4, blk=EV_BLK):
    return {"address": "0xagg", "blockNumber": hex(blk),
            "topics": [bytes.fromhex(sch._ANSWER_UPDATED[2:]), int(price * 1e8).to_bytes(32, "big"),
                       rnd.to_bytes(32, "big")]}


def _schedule(monkeypatch, asset="cbXRP"):
    windows = []
    monkeypatch.setattr(sch, "set_apply_window", lambda a, ts, pr, r=0: windows.append((a, ts, r)))
    monkeypatch.setattr(sch, "_get_applied_price", lambda *a: None)
    monkeypatch.setattr(sch, "_get_feed_answer", lambda w3, a: (76, 1.3))
    pending: dict = {}
    sch._handle_log(_answer_log(), {"0xagg": asset}, {asset: 10.0}, {}, pending,
                    lambda b: EV_TS, "0xoracle", {asset: "0xtok"}, None)
    return pending[asset], windows


def test_schedule_off_keeps_clock_cutoff(monkeypatch):
    p, windows = _schedule(monkeypatch)
    assert p["apply_ts"] == EV_TS + 10.0                       # = ts(N*) − 2 — как было
    assert p["detect_ts"] == EV_TS + 10.0 - sch._TIGHT_WINDOW_LEAD
    assert (p["n_star"], p["t_star"]) == (N_STAR, T_STAR)      # для метрики vs_N* — и при off
    assert p["baseline"] is None
    assert windows == [("cbXRP", EV_TS + 10.0, 77)]


def test_schedule_on_moves_window_to_sealed_nstar(monkeypatch):
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", True)
    p, windows = _schedule(monkeypatch)
    assert p["apply_ts"] == pytest.approx(T_STAR + 0.3)         # `latest` отдаёт N*
    assert p["detect_ts"] == pytest.approx(T_STAR - 0.3)
    assert p["baseline"] == 1.3                                # фид, а не пустой AaveOracle
    assert windows == [("cbXRP", pytest.approx(T_STAR + 0.3), 77)]


def test_unlock_moves_detection_to_now(monkeypatch):
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", True)
    p, _ = _schedule(monkeypatch)
    pending = {"cbXRP": p}
    monkeypatch.setattr(sch, "mark_svr_unlock", lambda *a: None)
    monkeypatch.setattr(sch._svr_shot, "on_unlock", lambda *a: None)
    log = {"address": "0xagg", "blockNumber": hex(EV_BLK + 1), "topics": [bytes.fromhex(sch._SECONDARY_ROUND[2:])]}
    t0 = time.time()
    sch._handle_log(log, {"0xagg": "cbXRP"}, {"cbXRP": 10.0}, {"cbXRP": 77}, pending,
                    lambda b: EV_TS, "0xoracle", {"cbXRP": "0xtok"}, None)
    assert pending["cbXRP"]["is_unlock"] is True
    assert pending["cbXRP"]["detect_ts"] <= t0 + 0.1


# ── newHeads: созрел по номеру блока ─────────────────────────────────────────

def test_nh_due_by_block_number_and_clock():
    far = time.time() + 100
    pending = {"cbXRP": {"n_star": 500, "detect_ts": far, "baseline": 1.0},
               "WETH": {"detect_ts": time.time() - 1, "baseline": 2.0},
               "SOL": {"n_star": 600, "detect_ts": far}}
    tok = {"cbXRP": "0x1", "WETH": "0x2", "SOL": "0x3"}
    now = time.time()
    assert sch._nh_due(pending, tok, now, 0) == [("WETH", 2.0)]                 # off: только часы
    assert sorted(sch._nh_due(pending, tok, now, 500)) == [("WETH", 2.0), ("cbXRP", 1.0)]
    assert sch._nh_due({"X": {"n_star": 1, "detect_ts": 0}}, tok, now, 5) == []  # нет токена — мимо


def test_nh_due_legacy_entry_without_detect_ts():
    now = time.time()
    assert sch._nh_due({"WETH": {"apply_ts": now + 0.2}}, {"WETH": "0x"}, now, 0) == [("WETH", None)]
    assert sch._nh_due({"WETH": {"apply_ts": now + 5}}, {"WETH": "0x"}, now, 0) == []


# ── метрика побудки — в обоих состояниях ─────────────────────────────────────

def test_wake_vs_nstar_counts_early_and_ok(capsys):
    now = time.time()
    sch._wake_morpho("cbXRP", 1, "cutoff", now + 2.0)          # как на проде: ts(N*)−2
    sch._wake_morpho("cbADA", 1, "applied", now - 0.5)         # после запечатывания N*
    sch._wake_morpho("cbDOGE", 1, "unlock", now + 10.0)        # разлок Atlas — не считается
    out = capsys.readouterr().out
    assert "via=cutoff vs_N*=-2.00s" in out
    assert "via=applied vs_N*=+0.50s" in out
    assert (sch._stats["wake_early"], sch._stats["wake_ok"]) == (1, 1)


def test_wake_without_t_star_prints_as_before(capsys):
    sch._wake_morpho("cbXRP", 2, "unlock-ws")
    assert capsys.readouterr().out.strip().endswith("via=unlock-ws")


def test_stats_line_has_flag_and_lag(monkeypatch):
    line = sch._stats_line()
    assert line["by_feed"] is False and "applied_lag_p50_ms" not in line
    monkeypatch.setattr(config, "SVR_APPLIED_BY_FEED", True)
    sch._note_applied_lag({"t_star": time.time() - 0.4})
    sch._note_applied_lag({"t_star": None})                    # без N* — не пишется
    line = sch._stats_line()
    assert line["by_feed"] is True
    assert 350 <= line["applied_lag_p50_ms"] <= 600
