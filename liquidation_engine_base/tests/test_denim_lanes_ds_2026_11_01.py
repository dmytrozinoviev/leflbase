"""DS (01.11): denim_feed — параллельные источники (полосы h / l / hl), дедуп заголовков по номеру и логов
по (блок, tx, logIndex), общая голова для дочитки, полоса только логов не рвётся от тишины."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import pytest

import config
import services.denim_feed as dn
import services.flashblocks_feed as fb
from tests.test_denim_feed_2026_10_31 import T, _FakeWS, _clean, _head, _log, _note  # noqa: F401


def _stop_after(k):
    """Полоса логов тишину переживает → тесту нужен выход: на k-м вызове фида появляется новый адрес."""
    calls = {"n": 0}

    def watch(m):
        calls["n"] += 1
        return ["0x1"] if calls["n"] < k else ["0x1", "0x2"]
    return watch


def _run(script, kinds, lane, last_head, **patches):
    ws = _FakeWS(script)
    watch = patches.get("watch") or (_stop_after(len(script) + 2) if kinds == "l" else (lambda m: ["0x1"]))
    with patch("websockets.sync.client.connect", lambda *a, **k: ws), \
            patch.object(fb, "_watch_addresses", watch), \
            patch.object(config, "DENIM_RECV_TIMEOUT_SEC", 0.01, create=True), \
            patch.object(config, "DENIM_LOGS_ONLY_IDLE_SEC", 0.01, create=True):
        try:
            dn._run_conn("wss://x.example/k", None, None, last_head, kinds=kinds, lane=lane, reporter=False)
        except TimeoutError:
            pass
    return ws


def _subs(kinds):
    out = []
    if "h" in kinds:
        out.append(json.dumps({"id": 1, "result": "0xH"}))
    if "l" in kinds:
        out.append(json.dumps({"id": 2, "result": "0xL"}))
    return out


# ── разбор DENIM_WS_LANES ────────────────────────────────────────────────────

def test_lanes_default_is_single_hl_ring_of_ws_urls():
    with patch.object(config, "DENIM_WS_LANES", "", create=True), \
            patch.object(config, "DENIM_WS_URLS", ("wss://a", "wss://b"), create=True):
        assert dn._lanes() == [("hl", ["wss://a", "wss://b"])]


def test_lanes_resolve_env_https_to_wss_infura_ws_path_and_inline_comment(monkeypatch):
    monkeypatch.setenv("X_INFURA", "https://base-mainnet.infura.io/v3/KEY1  # коммент systemd")
    monkeypatch.setenv("X_INFURA2", "https://base-mainnet.infura.io/v3/KEY2")
    monkeypatch.setenv("X_CS", "https://base-mainnet.core.chainstack.com/CSKEY")
    spec = ("hl=wss://base-rpc.publicnode.com, h=env:X_INFURA|env:X_INFURA2, l=env:X_CS, "
            "l=env:X_MISSING, zz=wss://bad, h=")
    with patch.object(config, "DENIM_WS_LANES", spec, create=True):
        lanes = dn._lanes()
    assert lanes == [
        ("hl", ["wss://base-rpc.publicnode.com"]),
        ("h", ["wss://base-mainnet.infura.io/ws/v3/KEY1", "wss://base-mainnet.infura.io/ws/v3/KEY2"]),
        ("l", ["wss://base-mainnet.core.chainstack.com/CSKEY"]),
    ]


# ── подписки по видам ────────────────────────────────────────────────────────

def test_heads_only_and_logs_only_lanes_subscribe_only_their_kind():
    ws = _run(_subs("h"), "h", "L1h", [0])
    assert [m["params"][0] for m in ws.sent] == ["newHeads"]
    ws = _run(_subs("l"), "l", "L2l", [0])
    assert [m["params"][0] for m in ws.sent] == ["logs"]


def test_logs_only_lane_survives_silence_and_resubscribes_on_new_address():
    """Тишина у полосы логов — норма (TimeoutError не рвёт соединение); новый адрес фида → выход на переподписку."""
    calls = {"n": 0}

    def watch(m):
        calls["n"] += 1
        return ["0x1"] if calls["n"] <= 3 else ["0x1", "0x2"]

    script = _subs("l") + [TimeoutError(), TimeoutError()]
    ws = _run(script, "l", "L2l", [0], watch=watch)
    assert ws.q == []                       # обе паузы пережиты, выход — по новому адресу, не по исключению


# ── дедуп между полосами ─────────────────────────────────────────────────────

def test_same_log_and_head_from_two_lanes_handled_once():
    dn._state["active"] = True
    dn._lanes_st.update({"L0hl": {"kinds": "hl", "host": "a", "up": True},
                         "L1hl": {"kinds": "hl", "host": "b", "up": True}})
    handled, heads = [], []
    liq = _log(fb._T_MORPHO_LIQ, 100, 3, blockHash="0x" + "bb" * 32)
    script = _subs("hl") + [_note("0xL", liq), _note("0xH", _head(100, T, T * 1000 + 200)), TimeoutError()]
    real_on_head = dn._on_head
    with patch.object(fb, "_handle_liquidation", lambda log, t0: handled.append(log["blockNumber"])), \
            patch.object(dn, "_schedule_recheck", lambda n: None), \
            patch.object(dn, "_on_head", lambda h, t, q: heads.append(h["number"]) or real_on_head(h, t, q)):
        last = [0]
        _run(list(script), "hl", "L0hl", last)
        _run(list(script), "hl", "L1hl", last)
    assert handled == ["0x64"]
    assert heads == ["0x64"]
    st = dn._lanes_st
    assert (st["L0hl"]["h1"], st["L0hl"]["l1"]) == (1, 1)
    assert (st["L1hl"].get("h1", 0), st["L1hl"].get("l1", 0), st["L1hl"]["heads"], st["L1hl"]["logs"]) == (0, 0, 1, 1)
    line = dn._lanes_line()
    assert line == " | lanes x:h1/1,l1/1 x:h0/1,l0/1"     # хост — из URL подключения


def test_removed_log_passes_dedup_as_separate_event():
    dn._state["active"] = True
    k1 = dn._log_key(_log(fb._T_MORPHO_LIQ, 100, 3))
    k2 = dn._log_key(_log(fb._T_MORPHO_LIQ, 100, 3, removed=True))
    assert k1 != k2


def test_gap_catchup_uses_shared_head_across_lanes():
    """Полоса A — 100, полоса B — 101 (не пропуск), A — 103 → дочитка только 102."""
    dn._state["active"] = True
    gaps = []
    last = [0]
    with patch.object(dn, "_catchup", lambda s, a, b, kind="gaps": gaps.append((a, b))), \
            patch.object(dn, "_schedule_recheck", lambda n: None):
        _run(_subs("h") + [_note("0xH", _head(100, T, T * 1000))], "h", "A", last)
        _run(_subs("h") + [_note("0xH", _head(101, T, T * 1000 + 200))], "h", "B", last)
        _run(_subs("h") + [_note("0xH", _head(101, T, T * 1000 + 200)),
                           _note("0xH", _head(103, T, T * 1000 + 600))], "h", "A", last)
    assert gaps == [(102, 102)]
    assert last == [103]


def test_worker_starts_one_thread_per_lane_and_reports_from_status():
    started = []

    def fake_loop(lane, kinds, urls, body_q, last_head, reporter):
        started.append((lane, kinds, tuple(urls), reporter))

    with patch.object(config, "DENIM_WS_LANES", "hl=wss://p, h=wss://i1|wss://i2, l=wss://c", create=True), \
            patch.object(config, "FLASHBLOCKS_FEED_ENABLED", True, create=True), \
            patch.object(dn, "_lane_loop", fake_loop), patch.object(dn, "_status_worker", lambda: None), \
            patch.object(dn, "_body_worker", lambda q: None):
        dn.denim_feed_worker()
    assert sorted(started) == [("L0hl", "hl", ("wss://p",), False), ("L1h", "h", ("wss://i1", "wss://i2"), False),
                               ("L2l", "l", ("wss://c",), False)]
    assert dn._status.get("report_in_status") is True
    assert dn._src_text() == "p(hl)✗ i1(h)✗ c(l)✗"
    dn._status.pop("report_in_status", None)
    dn._reset_dedup()


@pytest.fixture(autouse=True)
def _no_lane_leak():
    yield
    dn._reset_dedup()                      # таблица полос — модульная: не оставлять её чужим тестам (src в /denim)
    dn._status.pop("report_in_status", None)
