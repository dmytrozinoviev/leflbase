"""С4a (R2 W1, 31.10): поток Denim — newHeads + logs вместо флешблоков.

Переключатель по метке блока (auto/old/new), тень до метки, порядок разбора как у опроса (разлок после
ликвидаций пачки), отозванные логи, резерв опроса pending, подписки и дочитка пропущенных блоков."""

from __future__ import annotations

import json
import queue
import threading
import time
from unittest.mock import patch

import pytest

import config
import services.denim_feed as dn
import services.flashblocks_feed as fb

T = 1793901600
_AGG = "0x" + "ab" * 20


@pytest.fixture(autouse=True)
def _clean():
    dn._state.update(active=False, t_active=0.0, head=0, head_ts=0, t_head=0.0, url="")
    for k in dn._STATS:
        dn._STATS[k] = 0
    dn._lag_ms.clear()
    dn._disp_ms.clear()
    dn._reset_dedup()
    with fb._cursor_lock:
        fb._cursor_block, fb._cursor_ts = 0, 0.0
    with fb._seen_lock:
        fb._seen.clear()
    with patch.object(config, "DENIM_MODE", "auto", create=True), \
            patch.object(config, "DENIM_ACTIVATION_TS", T, create=True):
        yield
    dn._state.update(active=False, t_head=0.0)


def _head(n, ts, ts_ms=None):
    h = {"number": hex(n), "timestamp": hex(ts), "hash": "0x" + "11" * 32}
    if ts_ms is not None:
        h["timestampMs"] = hex(ts_ms)
    return h


def _log(topic0, blk, idx, tx="0x" + "aa" * 32, **kw):
    return {"address": _AGG, "topics": [topic0, "0x" + "00" * 12 + "cd" * 20, "0x" + "00" * 12 + "ef" * 20,
                                        "0x" + "00" * 12 + "12" * 20],
            "blockNumber": hex(blk), "logIndex": hex(idx), "transactionHash": tx, "data": "0x", **kw}


# ── режим и метка ────────────────────────────────────────────────────────────

def test_auto_switches_on_chain_confirmed_denim_and_stays():
    """С4d: метка сама не включает — шаг соседних заголовков < 2 с."""
    from services import base_time as bt
    bt.reset()
    nd = bt.denim_block()
    dn._maybe_activate(_head(nd - 1, T - 1))
    assert not dn.active()
    dn._maybe_activate(_head(nd, T + 1))                  # ≥ метки, но шаг 2 с — ещё не решено
    assert not dn.active()
    dn._maybe_activate(_head(nd + 1, T + 1, (T + 1) * 1000 + 200))
    assert dn.active() and bt.denim_block() == nd
    dn._maybe_activate(_head(nd + 2, T - 100))            # «обратно» не переключается
    assert dn.active()
    bt.reset()


def test_postponed_stays_old_and_warns_once(capsys):
    from services import base_time as bt
    bt.reset()
    dn._state["warned"] = ""
    sent = []
    nd = bt.denim_block()
    with patch.object(dn, "_tg", sent.append):
        for k in range(-2, 6):                            # 2-с блоки через метку
            dn._maybe_activate(_head(nd + k, T - 1 + 2 * (k + 1)))
    assert not dn.active() and bt.denim_state() == "postponed"
    assert len(sent) == 1 and "НЕ наступил" in sent[0]
    assert capsys.readouterr().out.count("[DENIM] ⚠️") == 1
    bt.reset()


def test_overdue_without_heads_warns_once():
    from services import base_time as bt
    bt.reset()
    dn._state["warned"] = ""
    sent = []
    with patch.object(dn, "_tg", sent.append), \
            patch.object(config, "DENIM_CONFIRM_GRACE_SEC", 30.0, create=True):
        dn._check_overdue(T + 10)
        assert not sent
        dn._check_overdue(T + 31)
        dn._check_overdue(T + 90)
    assert len(sent) == 1 and "не подтвердила" in sent[0]


def test_old_never_and_new_always():
    dn._state["active"] = True
    with patch.object(config, "DENIM_MODE", "old"):
        assert not dn.active()
    dn._state["active"] = False
    with patch.object(config, "DENIM_MODE", "new"):
        assert dn.active()
    with patch.object(config, "DENIM_MODE", "мусор"):
        assert dn.mode() == "auto"


def test_takes_over_needs_fresh_head():
    dn._state["active"] = True
    assert not dn.takes_over()                 # заголовков ещё не было
    dn._on_head(_head(5, T + 1), time.time(), None)
    assert dn.takes_over()
    dn._state["t_head"] = time.monotonic() - 10.0
    assert not dn.takes_over()


def test_head_lag_uses_timestamp_ms_when_present():
    dn._on_head(_head(5, T, (T * 1000) + 400), (T * 1000 + 380) / 1000.0, None)
    assert dn._lag_ms and abs(dn._lag_ms[-1] - (-20.0)) < 1.0


# ── разбор логов ─────────────────────────────────────────────────────────────

def test_dark_mode_counts_but_does_not_dispatch():
    with patch.object(fb, "_handle_answer_updated") as au, patch.object(fb, "_handle_liquidation") as lq:
        n = dn._dispatch([_log(fb._T_ANSWER_UPDATED, 10, 0), _log(fb._T_MORPHO_LIQ, 10, 1)], time.time())
    assert n == 0 and not au.called and not lq.called
    assert dn._STATS["logs_dark"] == 2


def test_unlock_after_liquidations_of_same_tx_and_removed_skipped():
    dn._state["active"] = True
    order = []
    with patch.object(fb, "_handle_liquidation", lambda log, t0: order.append(("liq", log["logIndex"]))), \
            patch.object(fb, "_handle_secondary_round", lambda log, m: order.append(("unlock", log["logIndex"]))), \
            patch.object(fb, "_handle_answer_updated", lambda log, m: order.append(("au", log["logIndex"]))):
        # пришли не по порядку: разлок idx 0 (Atlas), ликвидации idx 2/1, отозванный лог idx 3
        n = dn._dispatch([_log(fb._T_MORPHO_LIQ, 10, 2), _log(fb._T_SECONDARY_ROUND, 10, 0),
                          _log(fb._T_ANSWER_UPDATED, 10, 1),
                          _log(fb._T_MORPHO_LIQ, 10, 3, removed=True)], time.time())
    assert order == [("au", "0x1"), ("liq", "0x2"), ("unlock", "0x0")]
    assert n == 3 and dn._STATS["removed"] == 1


def test_log_from_passed_block_is_dropped_by_shared_cursor():
    dn._state["active"] = True
    fb._block_is_stale(20)
    with patch.object(fb, "_handle_liquidation") as lq:
        dn._dispatch([_log(fb._T_MORPHO_LIQ, 19, 0)], time.time())
    assert not lq.called


def test_answer_updated_reaches_real_handler_with_real_round():
    """Канонический лог: раунд из лога (не угадан), src=denim — как опросный, не как кадр потока."""
    dn._state["active"] = True
    seen = {}
    with patch.object(fb, "_note_round", lambda a, r, b, t="": seen.update(r=r, b=b)), \
            patch("services.flashblocks_feed.get_aggregator_map", lambda: {}):
        log = _log(fb._T_ANSWER_UPDATED, 77, 0)
        log["topics"][2] = "0x" + (4242).to_bytes(32, "big").hex()
        dn._dispatch([log], time.time())
    assert seen == {"r": 4242, "b": 77}
    assert fb._frame_recv_t[0] == 0.0          # время приёма пачки сброшено после разбора


# ── резерв старого пути ──────────────────────────────────────────────────────

def test_poll_worker_stands_by_while_denim_stream_alive():
    stop = threading.Event()
    polls = []
    with patch.object(fb, "KILL_EVENT", stop), patch.object(fb, "_denim", lambda takeover: True), \
            patch.object(fb, "_poll_once", lambda *a: polls.append(1)), \
            patch.object(fb, "_preconf_urls", lambda: ["http://x"]), \
            patch.object(config, "FLASHBLOCKS_FEED_ENABLED", True):
        t = threading.Thread(target=fb.flashblocks_feed_worker, daemon=True)
        t.start()
        time.sleep(0.5)
        stop.set()
        t.join(2.0)
    assert polls == []


def test_poll_worker_resumes_when_stream_dies():
    stop = threading.Event()
    polls = []
    with patch.object(fb, "KILL_EVENT", stop), patch.object(fb, "_denim", lambda takeover: False), \
            patch.object(fb, "_poll_once", lambda *a: polls.append(1)), \
            patch.object(fb, "_preconf_urls", lambda: ["http://x"]), \
            patch.object(fb, "_is_armed", lambda: True), \
            patch("services.flashblocks_feed.get_aggregator_map", lambda: {"a": "B"}), \
            patch.object(config, "FLASHBLOCKS_FEED_ENABLED", True):
        t = threading.Thread(target=fb.flashblocks_feed_worker, daemon=True)
        t.start()
        time.sleep(0.5)
        stop.set()
        t.join(2.0)
    assert polls


def test_fb_denim_helper():
    dn._state["active"] = True
    assert fb._denim(takeover=False) is True
    assert fb._denim(takeover=True) is False   # заголовков нет — опрос не глушим
    dn._on_head(_head(5, T + 1), time.time(), None)
    assert fb._denim(takeover=True) is True


# ── транспорт на подставном сокете ───────────────────────────────────────────

class _FakeWS:
    """Сценарий recv: строки/исключения; timeout=0 → TimeoutError, если очередь пуста."""

    def __init__(self, script):
        self.q = list(script)
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, s):
        m = json.loads(s)
        if m.get("method") == "eth_chainId":       # HJ2: проверка цепи на подключении — отвечаем Base
            self.q.insert(0, json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": "0x2105"}))
            return
        self.sent.append(m)

    def recv(self, timeout=None):
        if not self.q:
            raise TimeoutError
        item = self.q.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _note(sub, res):
    return json.dumps({"jsonrpc": "2.0", "method": "eth_subscription",
                       "params": {"subscription": sub, "result": res}})


def test_sub_id_waits_for_own_reply_and_keeps_early_notifications():
    early_head = _note("0xH", _head(1, T))
    ws = _FakeWS([json.dumps({"id": 1, "result": "0xH"}), early_head, json.dumps({"id": 2, "result": "0xL"})])
    c = dn._Conn(ws, ("0x1",), None, None)
    c.subscribe()
    assert (c.sub_heads, c.sub_logs) == ("0xH", "0xL")
    assert len(c.early) == 1
    assert ws.sent[1]["params"][0] == "logs" and ws.sent[1]["params"][1]["topics"] == [dn._TOPICS]


def test_run_conn_activates_before_logs_of_same_batch_and_catches_up_gap():
    """Пачка: лог блока T и его заголовок пришли вместе → подтверждение Denim раньше разбора лога;
    затем пропуск 3 блоков (переподключение) → дочитка ликвидаций диапазоном."""
    script = [json.dumps({"id": 1, "result": "0xH"}), json.dumps({"id": 2, "result": "0xL"}),
              _note("0xL", _log(fb._T_MORPHO_LIQ, 100, 0)), _note("0xH", _head(100, T, T * 1000 + 200)),
              TimeoutError(),                       # конец пачки (recv timeout=0)
              _note("0xH", _head(104, T + 1)),
              TimeoutError(), TimeoutError()]       # конец пачки; сокет молчит → выход
    ws = _FakeWS(script)
    from services import base_time as bt
    bt.observe_head(99, T * 1000)              # С4d: прошлый заголовок — шаг 200 мс к блоку 100 подтверждает Denim
    handled, gaps, rechecks = [], [], []
    with patch("websockets.sync.client.connect", lambda *a, **k: ws), \
            patch.object(fb, "_watch_addresses", lambda m: ["0x1"]), \
            patch.object(fb, "_handle_liquidation", lambda log, t0: handled.append(log["blockNumber"])), \
            patch.object(dn, "_catchup", lambda s, a, b, kind="gaps": gaps.append((a, b))), \
            patch.object(dn, "_schedule_recheck", lambda n: rechecks.append(n)), \
            patch.object(config, "DENIM_RECV_TIMEOUT_SEC", 0.01, create=True):
        with pytest.raises(TimeoutError):
            dn._run_conn("wss://x", None, None, [0])
    assert dn.active()
    assert handled == ["0x64"]
    assert gaps == [(101, 103)]
    assert rechecks == [100]                   # прогрев подписки — сверка от первого заголовка соединения


def test_recheck_after_resubscribe_covers_first_blocks_of_connection():
    dn._state.update(active=True, head=130)
    done = threading.Event()
    calls = []

    def _cu(session, frm, to, kind="gaps"):
        calls.append((frm, to, kind))
        done.set()

    with patch.object(dn, "_catchup", _cu), patch.object(config, "DENIM_RESUB_RECHECK_SEC", 0.01, create=True), \
            patch.object(config, "DENIM_RESUB_RECHECK_BLOCKS", 25, create=True):
        dn._schedule_recheck(100)
        assert done.wait(2.0)
    assert calls == [(100, 124, "rechecks")]


def test_catchup_reads_only_liquidations_in_bounded_range():
    dn._state["active"] = True
    calls, handled = [], []

    def _rpc(session, method, params):
        calls.append((method, params[0]))
        return [_log(fb._T_MORPHO_LIQ, 90, 0), _log(fb._T_MORPHO_LIQ, 91, 0, removed=True)]

    with patch.object(fb, "_rpc", _rpc), patch.object(fb, "_watch_addresses", lambda m: ["0x1"]), \
            patch.object(fb, "_handle_liquidation", lambda log, t0: handled.append(log["blockNumber"])), \
            patch.object(config, "DENIM_CATCHUP_MAX_BLOCKS", 10, create=True):
        dn._catchup(None, 1, 200)
    method, flt = calls[0]
    assert method == "eth_getLogs" and flt["fromBlock"] == hex(191) and flt["toBlock"] == hex(200)
    assert flt["topics"] == [dn._LIQ_TOPICS]
    assert handled == ["0x5a"]


def test_head_queues_own_tx_check_only_when_we_have_tx_in_flight():
    dn._state["active"] = True
    q: queue.Queue = queue.Queue()
    with patch.object(fb, "_pending_tx_snapshot", lambda: {}):
        dn._on_head(_head(7, T + 1), time.time(), q)
    assert q.empty()
    with patch.object(fb, "_pending_tx_snapshot", lambda: {"0xabc": time.time()}):
        dn._on_head(_head(8, T + 1), time.time(), q)
    assert q.get_nowait() == 8


def test_old_mode_worker_does_not_start():
    with patch.object(config, "DENIM_MODE", "old"), patch.object(dn, "_run_conn") as rc:
        dn.denim_feed_worker()
    assert not rc.called


def test_dno_no_overdue_push_long_after_activation(monkeypatch):
    """DNO 20.11: после окна метки (рестарт через 2 недели) — без пуша «не подтвердила»."""
    from services import denim_feed as dn
    from services import base_time as bt
    import config
    pushes = []
    monkeypatch.setattr(dn, "_tg", lambda t: pushes.append(t))
    monkeypatch.setattr(dn, "mode", lambda: "auto")
    monkeypatch.setattr(bt, "denim_state", lambda: "planned")
    dn._state["warned"] = None
    act = int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))
    dn._check_overdue(act + 15 * 86400)
    assert pushes == []
    dn._check_overdue(act + 60)
    assert len(pushes) == 1
    dn._state["warned"] = None
