"""L3 Moonwell worker: M1, preconf hook and round scheduling are local-only tests."""
from __future__ import annotations

import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import config
from web3 import Web3
from web3.exceptions import ContractLogicError
from web3.providers.base import BaseProvider
from services import flashblocks_feed as fb
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC
from workers import moonwell_worker as mw
from analysis.moonwell_hf import AccountState, MarketState, EXP

AGG = "0x" + "ab" * 20


def _topic(n: int) -> str:
    return "0x" + format(n, "064x")


def _log(round_id=7):
    return {"address": AGG, "blockNumber": "0x64", "transactionHash": "0x" + "cd" * 32,
            "topics": [ANSWER_UPDATED_TOPIC, _topic(123_000_000), _topic(round_id)],
            "data": _topic(1_700_000_000)}


def _clear_rounds():
    while True:
        try:
            mw._rounds.get_nowait()
        except queue.Empty:
            break
    mw._round_keys.clear()
    mw._ocr2_aggs.clear()
    mw._round_ready.clear()


def test_m1_off_does_not_enqueue_or_add_moonwell_to_flashblocks_filter():
    _clear_rounds()
    with patch.object(config, "moonwell_mode", return_value="off"):
        mw.on_preconf_answer(_log())
        assert mw.get_stats()["queued"] == 0
        fb._watch_cache.clear()
        assert AGG not in fb._watch_addresses({})


def test_flashblocks_hook_enqueues_unknown_generic_ocr2_round_for_moonwell():
    _clear_rounds()
    # AGG is intentionally absent from the generic engine map: Moonwell has its own
    # wrapper registry and must still receive this AnswerUpdated.
    mw._ocr2_aggs.add(AGG)
    with patch.object(config, "moonwell_mode", return_value="shadow"):
        fb._handle_answer_updated(_log(), {})
    assert mw.get_stats()["queued"] == 1
    assert mw._rounds.get_nowait()["address"] == AGG


def test_unresolved_or_non_moonwell_answer_is_not_queued():
    _clear_rounds()
    with patch.object(config, "moonwell_mode", return_value="shadow"):
        mw.on_preconf_answer(_log())
    assert mw.get_stats()["queued"] == 0


def test_watch_set_refreshes_after_moonwell_resolves_aggregators():
    fb._watch_cache.clear()
    with patch.object(config, "moonwell_mode", return_value="shadow"), \
         patch.object(mw, "ocr2_aggregators", return_value=[]):
        first = fb._watch_addresses({})
    with patch.object(config, "moonwell_mode", return_value="shadow"), \
         patch.object(mw, "ocr2_aggregators", return_value=[AGG]):
        second = fb._watch_addresses({})
    assert AGG not in first and AGG in second


def test_reactive_fires_once_for_a_real_transition_and_respects_state():
    state = mw.WorkerState()
    borrower = "0x" + "11" * 20
    book = SimpleNamespace(markets_block=99)
    account = SimpleNamespace(borrow={"loan": 1})
    cand = {"borrower": borrower, "pair": {"gross_usd": 9}, "hf": 0.99}
    with patch.object(config, "MOONWELL_REACTIVE", True), \
         patch.object(config, "MOONWELL_REACTIVE_COOLDOWN_SEC", 10.0), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 7, 7]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=100, now=100.0)  # baseline
        mw._reactive(book, state, ts=101, now=101.0)  # 0 -> positive
        mw._reactive(book, state, ts=102, now=102.0)  # remains positive
    assert submit.call_count == 1


def test_reactive_real_submit_forwards_worker_keywords_to_arm():
    """No submit mock: the prep executor must invoke arm with worker's kwargs."""
    state = mw.WorkerState()
    borrower = "0x" + "44" * 20
    book = SimpleNamespace(markets_block=99)
    account = SimpleNamespace(borrow={"loan": 1})
    cand = {"borrower": borrower, "pair": {"gross_usd": 9}, "hf": 0.99}
    called = threading.Event()
    received = {}

    def arm(*args, **kwargs):
        received["args"], received["kwargs"] = args, kwargs
        called.set()

    with patch.object(config, "MOONWELL_REACTIVE", True), \
         patch.object(config, "moonwell_mode", return_value="shadow"), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 7]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_shot.arm", side_effect=arm):
        mw._reactive(book, state, ts=100, now=100.0)  # baseline
        mw._reactive(book, state, ts=101, now=101.0)  # 0 -> positive
        assert called.wait(1.0)
    assert received["args"] == (cand, book)
    assert received["kwargs"]["kind"] == "reactive"
    assert received["kwargs"]["ts_target"] == 101
    assert received["kwargs"]["n_target"] == 100   # lands in the block being built (L4 §2)


def test_block_cursor_reads_unseen_range_once():
    calls = []
    book = SimpleNamespace(
        tick=lambda _: (12, 100), log_filter=lambda: {}, dirty=set(), accounts={},
        tiers=lambda: {"hot": []}, refresh=lambda *_: 0,
    )
    state = mw.WorkerState(last_log_block=9, last_hot=1000.0, last_full=1000.0)
    with patch("workers.moonwell_worker._reactive"), \
         patch.object(config, "MOONWELL_CATCHUP_WINDOW", 2000):
        mw.run_once(book, SimpleNamespace(), state=state,
                    log_reader=lambda frm, to, _: calls.append((frm, to)) or [])
    assert calls == [(10, 12)] and state.last_log_block == 12


def test_log_failure_keeps_cursor_but_does_not_skip_book_maintenance():
    refreshed = []
    book = SimpleNamespace(
        tick=lambda _: (12, 100), log_filter=lambda: {}, dirty={"dirty"}, accounts={},
        tiers=lambda: {"hot": []}, refresh=lambda addrs, block: refreshed.append((list(addrs), block)),
    )
    state = mw.WorkerState(last_log_block=9, last_hot=1000.0, last_full=1000.0)
    with patch("workers.moonwell_worker._reactive") as reactive, \
         patch.object(config, "MOONWELL_CATCHUP_WINDOW", 100), \
         patch.object(config, "MOONWELL_CATCHUP_BATCHES", 4):
        mw.run_once(book, SimpleNamespace(), state=state,
                    log_reader=lambda *_: (_ for _ in ()).throw(RuntimeError("range rejected")))
    assert state.last_log_block == 9
    assert refreshed[0] == (["dirty"], 12)
    reactive.assert_called_once()


def test_call_checksums_lowercase_book_address_before_web3_boundary(monkeypatch):
    seen = {}

    class Eth:
        def call(self, tx, block):
            seen.update(tx=tx, block=block)
            return b"\x00" * 32

    monkeypatch.setattr("services.rpc_protocol_pool.get_protocol_w3", lambda: SimpleNamespace(eth=Eth()))
    mw._call()("0xfbb21d0380bee3312b33c4353c8936a0f13ef26c", b"\x12\x34", "latest")
    assert seen["tx"]["to"] == "0xfBb21d0380beE3312B33c4353c8936a0F13EF26C"


def test_call_retries_transport_error_on_rotated_protocol_provider(monkeypatch):
    from services import rpc_protocol_pool

    first = SimpleNamespace(eth=SimpleNamespace(call=Mock(side_effect=RuntimeError("429 too many requests"))))
    second = SimpleNamespace(eth=SimpleNamespace(call=Mock(return_value=b"\x00" * 32)))
    rotated = []
    monkeypatch.setattr(rpc_protocol_pool, "get_protocol_w3", Mock(side_effect=[first, second]))
    monkeypatch.setattr(rpc_protocol_pool, "on_protocol_429", lambda exc, w3: rotated.append((exc, w3)))
    monkeypatch.setattr(config, "MOONWELL_CALL_RETRIES", 2)
    assert mw._call()("0xfbb21d0380bee3312b33c4353c8936a0f13ef26c", b"\x12\x34", "latest") == b"\x00" * 32
    assert len(rotated) == 1 and rotated[0][1] is first
    assert first.eth.call.call_count == 1 and second.eth.call.call_count == 1


def test_call_retries_quota_error_on_rotated_protocol_provider(monkeypatch):
    from services import rpc_protocol_pool

    first = SimpleNamespace(eth=SimpleNamespace(call=Mock(side_effect=RuntimeError("402 Payment Required"))))
    second = SimpleNamespace(eth=SimpleNamespace(call=Mock(return_value=b"\x00" * 32)))
    cooled = []
    monkeypatch.setattr(rpc_protocol_pool, "get_protocol_w3", Mock(side_effect=[first, second]))
    monkeypatch.setattr(rpc_protocol_pool, "on_protocol_429", lambda exc, w3: cooled.append((exc, w3)))
    monkeypatch.setattr(config, "MOONWELL_CALL_RETRIES", 2)
    assert mw._call()("0xfbb21d0380bee3312b33c4353c8936a0f13ef26c", b"\x12\x34", "latest") == b"\x00" * 32
    assert len(cooled) == 1 and cooled[0][1] is first
    assert first.eth.call.call_count == 1 and second.eth.call.call_count == 1


def test_call_does_not_retry_contract_revert(monkeypatch):
    from services import rpc_protocol_pool

    w3 = SimpleNamespace(eth=SimpleNamespace(call=Mock(side_effect=ContractLogicError("execution reverted"))))
    get_w3 = Mock(return_value=w3)
    on_429 = Mock()
    monkeypatch.setattr(rpc_protocol_pool, "get_protocol_w3", get_w3)
    monkeypatch.setattr(rpc_protocol_pool, "on_protocol_429", on_429)
    monkeypatch.setattr(config, "MOONWELL_CALL_RETRIES", 3)
    try:
        mw._call()("0xfbb21d0380bee3312b33c4353c8936a0f13ef26c", b"\x12\x34", "latest")
    except ContractLogicError:
        pass
    else:
        raise AssertionError("contract revert must propagate")
    assert get_w3.call_count == 1 and on_429.call_count == 0


def test_logs_rotates_with_original_error_and_pool_signature(monkeypatch):
    from services import rpc_logs_pool

    err = RuntimeError("429 upstream")
    rotated = []
    monkeypatch.setattr(rpc_logs_pool, "get_logs_w3", lambda: "w3")
    monkeypatch.setattr(rpc_logs_pool, "acquire_logs_slot_low", lambda: None)
    monkeypatch.setattr(rpc_logs_pool, "get_logs_adaptive", lambda *_: (_ for _ in ()).throw(err))
    monkeypatch.setattr(rpc_logs_pool, "on_logs_429", lambda exc: rotated.append(exc))
    try:
        mw._logs(10, 20, {})
    except RuntimeError as got:
        assert got is err
    else:
        raise AssertionError("_logs must retain the original getLogs error")
    assert rotated == [err]


def test_logs_checksums_lowercase_filter_before_real_web3_validation(monkeypatch):
    from services import rpc_logs_pool

    seen = {}

    class Provider(BaseProvider):
        def make_request(self, method, params):
            seen["method"], seen["params"] = method, params
            return {"jsonrpc": "2.0", "id": 1, "result": []}

    monkeypatch.setattr(rpc_logs_pool, "get_logs_w3", lambda: Web3(Provider()))
    monkeypatch.setattr(rpc_logs_pool, "acquire_logs_slot_low", lambda: None)
    monkeypatch.setattr(rpc_logs_pool, "_providers", [])
    assert mw._logs(10, 20, {"address": ["0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"], "topics": []}) == []
    assert seen["method"] == "eth_getLogs"
    assert seen["params"][0]["address"] == ["0xfBb21d0380beE3312B33c4353c8936a0F13EF26C"]


def test_logs_does_not_cool_shared_pool_for_local_error(monkeypatch):
    from services import rpc_logs_pool

    cooled = []
    monkeypatch.setattr(rpc_logs_pool, "get_logs_w3", lambda: object())
    monkeypatch.setattr(rpc_logs_pool, "acquire_logs_slot_low", lambda: None)
    monkeypatch.setattr(rpc_logs_pool, "get_logs_adaptive", lambda *_: (_ for _ in ()).throw(ValueError("bad filter")))
    monkeypatch.setattr(rpc_logs_pool, "on_logs_429", lambda exc: cooled.append(exc))
    try:
        mw._logs(10, 20, {})
    except ValueError:
        pass
    else:
        raise AssertionError("local error must propagate")
    assert cooled == []


def test_transient_startup_error_retries_inside_worker_before_supervisor_can_alert(monkeypatch):
    kill = threading.Event()

    class Book:
        created = 0

        def __init__(self, call, log):
            type(self).created += 1
            self.number = type(self).created
            self._call = call
            self.markets, self.feeds, self.accounts = {}, {}, {}
            self.markets_block, self.markets_ts = 100, 123

        def load_markets(self, _):
            if self.number == 1:
                raise RuntimeError("429 temporary")

        def seed_compact(self, _):
            return 0, 0, 90

        def tick(self, _):
            return 100, 123

        def refresh(self, *_):
            return 0

    class Feeds:
        def __init__(self, _):
            pass

        def resolve(self, *_args, **_kw):
            return {}

        def ocr2_aggregators(self):
            return []

        def summary(self):
            return "ok"

    monkeypatch.setattr(mw, "KILL_EVENT", kill)
    monkeypatch.setattr(mw, "MoonwellBook", Book)
    monkeypatch.setattr(mw, "MoonwellFeeds", Feeds)
    monkeypatch.setattr(mw, "_call", lambda: object())
    monkeypatch.setattr(mw, "_reactive", lambda *_args, **_kw: None)
    monkeypatch.setattr(mw, "run_once", lambda *_args, **_kw: kill.set())
    monkeypatch.setattr(config, "moonwell_mode", lambda: "shadow")
    monkeypatch.setattr(config, "MOONWELL_STARTUP_RETRIES", 3)
    monkeypatch.setattr(config, "MOONWELL_STARTUP_RETRY_SEC", 0.0)
    mw.moonwell_worker()
    assert Book.created == 2


def test_round_candidates_are_ranked_by_gross_profit_not_book_order():
    a, b = "0x" + "01" * 20, "0x" + "02" * 20
    accounts = {a: SimpleNamespace(borrow={"loan": 1}, assets_in=()),
                b: SimpleNamespace(borrow={"loan": 1}, assets_in=())}
    pairs = [[{"gross_usd": 2.0}], [{"gross_usd": 20.0}]]
    with patch("workers.moonwell_worker._snapshot", return_value=(accounts, {}, 1, 1)), \
         patch("workers.moonwell_worker.hf", return_value=0.99), \
         patch("workers.moonwell_shot.rank_pairs", side_effect=pairs):
        got = mw._candidates(SimpleNamespace(), ts=1)
    assert [x["borrower"] for x in got] == [b, a]


def test_round_candidates_require_the_round_market_and_a_new_shortfall():
    coll, loan = "coll", "loan"
    markets = {
        coll: MarketState(m=coll, cf=EXP // 2, price=EXP, exchange_rate=EXP),
        loan: MarketState(m=loan, cf=0, price=EXP, exchange_rate=EXP, borrow_index=EXP),
    }
    transition = AccountState(a="transition", assets_in=(coll, loan), m_balance={coll: 100 * EXP},
                              borrow={loan: 40 * EXP}, borrow_index_at={loan: EXP})
    hanging = AccountState(a="hanging", assets_in=(coll, loan), m_balance={coll: 100 * EXP},
                           borrow={loan: 60 * EXP}, borrow_index_at={loan: EXP})
    unrelated = AccountState(a="unrelated", assets_in=(loan,), borrow={loan: 40 * EXP},
                             borrow_index_at={loan: EXP})
    pair = {"gross_usd": 10, "m_loan": loan, "m_coll": coll}
    with patch("workers.moonwell_worker._snapshot", return_value=({"transition": transition, "hanging": hanging,
                                                                       "unrelated": unrelated}, markets, EXP // 2, EXP)), \
         patch("workers.moonwell_shot.rank_pairs", return_value=[pair]) as pick:
        got = mw._candidates(SimpleNamespace(), ts=1, prices={coll: EXP // 2}, round_markets={coll})
    assert [c["borrower"] for c in got] == ["transition"]
    # MW-FIX R10: «висящий» отсекается точной проверкой по паре (после выбора пары), «чужой» — до неё
    assert [c.args[0].a for c in pick.call_args_list] == ["transition", "hanging"]
    pick.assert_any_call(transition, markets, close_factor=EXP // 2,
                         liquidation_incentive=EXP, ts=1, prices={coll: EXP // 2})


def _reactive_gate_fixture():
    borrower = "0x" + "33" * 20
    account = SimpleNamespace(borrow={"loan": 1})
    book = SimpleNamespace(markets_block=101)
    cand = {"borrower": borrower, "pair": {"gross_usd": 9, "m_loan": "0x" + "01" * 20,
                                               "m_coll": "0x" + "02" * 20, "quote": {"repay": 1}}, "hf": 0.99}
    return borrower, account, book, cand


def test_preflight_transport_error_is_retried_on_next_transition():
    borrower, account, book, cand = _reactive_gate_fixture()
    state = mw.WorkerState()
    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_REACTIVE_COOLDOWN_SEC", 10.0), \
         patch.object(config, "MOONWELL_ENABLED", "live"), patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 5, 5]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_worker._check_liquidatable", side_effect=["error", "yes"]), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=1, now=100.0)
        mw._reactive(book, state, ts=2, now=101.0)
        mw._reactive(book, state, ts=3, now=102.0)
    assert submit.call_count == 1


def test_preflight_no_sets_cooldown_and_is_not_rechecked():
    borrower, account, book, cand = _reactive_gate_fixture()
    state = mw.WorkerState()
    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_REACTIVE_COOLDOWN_SEC", 10.0), \
         patch.object(config, "MOONWELL_ENABLED", "live"), patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 5, 5]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_worker._check_liquidatable", return_value="no") as gate, \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=1, now=100.0)
        mw._reactive(book, state, ts=2, now=101.0)
        mw._reactive(book, state, ts=3, now=102.0)
    assert gate.call_count == 1 and submit.call_count == 0


def test_preflight_yes_arms_and_round_window_covers_missed_nstar():
    borrower, account, book, cand = _reactive_gate_fixture()
    state = mw.WorkerState(round_armed={borrower: 103})
    state.shortfall[borrower] = 0
    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_ENABLED", "live"), \
         patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[5, 0, 5]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_worker._check_liquidatable", return_value="yes"), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=1, now=100.0)  # first observed tick N*+1: suppressed
        book.markets_block = 104
        mw._reactive(book, state, ts=2, now=101.0)  # returns healthy
        mw._reactive(book, state, ts=3, now=102.0)  # new transition after window
    assert submit.call_count == 1


def test_node_error_without_transport_marker_is_error_and_retried():
    borrower, account, book, cand = _reactive_gate_fixture()
    book._call = Mock(side_effect=[Exception("header not found"), bytes(128)])
    state = mw.WorkerState()
    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_ENABLED", "live"), \
         patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 5, 5]), \
         patch("workers.moonwell_shot.encode_check", return_value=b"check"), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=1, now=100.0)  # baseline
        mw._reactive(book, state, ts=2, now=101.0)  # header-not-found: error, rollback
        mw._reactive(book, state, ts=3, now=102.0)  # retry succeeds
    assert book._call.call_count == 2 and submit.call_count == 1


def test_contract_logic_error_is_no_not_error():
    borrower, account, book, cand = _reactive_gate_fixture()
    book._call = lambda *args: (_ for _ in ()).throw(ContractLogicError("execution reverted: healthy"))
    with patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_shot.encode_check", return_value=b"check"):
        assert mw._check_liquidatable(book, cand) == "no"


def _round_fixture():
    book = SimpleNamespace(_lock=threading.Lock(), markets_block=100, markets_ts=1_700_000_000)
    feeds = SimpleNamespace(markets_of=lambda _agg: [SimpleNamespace(delay=10, m="coll")],
                            pending_prices=lambda _agg, _answer: {"coll": 1})
    return book, feeds


def test_round_without_candidates_is_printed_and_counted(capsys):
    """L3_PREP §18: a 0-candidate round must be visible, not silent."""
    book, feeds = _round_fixture()
    before = dict(mw._stats)
    with patch("workers.moonwell_worker._candidates", return_value=[]), \
         patch("workers.moonwell_shot.submit") as submit:
        mw._arm_round(book, feeds, _log(round_id=11), now=1_700_000_005)
    submit.assert_not_called()
    assert mw._stats["rounds"] == before["rounds"] + 1
    assert mw._stats["round_cands"] == before["round_cands"]
    assert mw._stats["round_late"] == before["round_late"]
    out = capsys.readouterr().out
    assert "[MW] OCR2" in out and "round=11" in out and "candidates=0" in out and "lead=+5.0s" in out


def test_late_round_with_candidate_is_counted_late():
    book, feeds = _round_fixture()
    before = dict(mw._stats)
    cand = {"borrower": "0x" + "01" * 20, "pair": {"gross_usd": 1.0}, "hf": 0.9}
    with patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_shot.submit"):
        mw._arm_round(book, feeds, _log(round_id=12), now=1_700_000_020)
    assert mw._stats["round_cands"] == before["round_cands"] + 1
    assert mw._stats["round_late"] == before["round_late"] + 1


def test_run_once_publishes_log_lag_and_heartbeat_reports_deltas(capsys):
    state = mw.WorkerState(last_log_block=90)
    book = SimpleNamespace(tick=lambda _b: (500, 1_700_000_000), log_filter=lambda: {}, dirty=set(),
                           tiers=lambda: {"hot": []}, refresh=lambda *_a: None, accounts={})
    with patch("workers.moonwell_worker._reactive"), patch.object(config, "MOONWELL_CATCHUP_BATCHES", 1), \
         patch.object(config, "MOONWELL_CATCHUP_WINDOW", 100):
        mw.run_once(book, SimpleNamespace(), state=state, log_reader=lambda *_a: [])
    assert mw._stats["log_cursor"] == 190 and mw._stats["lag"] == 310
    state.hb_prev = {"rounds": mw._stats["rounds"] - 2}
    state.pass_ms = [10.0, 30.0, 20.0]
    state.last_heartbeat = 1000.0
    with patch("workers.moonwell_shot.get_stats", return_value={"would_fire": 0, "skips": {"no_route": 4}}):
        mw._heartbeat(state, 1300.0)
    out = capsys.readouterr().out
    assert "[MW] heartbeat 5m:" in out and "rounds=2" in out and "lag=310" in out
    assert "pass_ms p50=20 max=30" in out and "no_route=4" in out
    assert state.pass_ms == [] and state.last_heartbeat == 1300.0


def test_reactive_uses_ts_of_block_being_built():
    """L4 §1: interest-only transition (E2 $1 315) exists only at ts(head) + 2 s."""
    state = mw.WorkerState(last_log_block=500)
    book = SimpleNamespace(tick=lambda _b: (500, 1_700_000_000), log_filter=lambda: {}, dirty=set(),
                           tiers=lambda: {"hot": []}, refresh=lambda *_a: None, accounts={})
    with patch("workers.moonwell_worker._reactive") as react:
        mw.run_once(book, SimpleNamespace(), state=state, log_reader=lambda *_a: [])
    assert react.call_args.kwargs["ts"] == 1_700_000_002


def test_reactive_preflight_runs_in_context_of_block_being_built():
    borrower, account, book, cand = _reactive_gate_fixture()
    state = mw.WorkerState()
    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_ENABLED", "live"), \
         patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_worker._snapshot", return_value=({borrower: account}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=[0, 5]), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch("workers.moonwell_worker._check_liquidatable", return_value="yes") as gate, \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=1_000, now=100.0)
        mw._reactive(book, state, ts=1_002, now=101.0)
    assert gate.call_args.kwargs == {"ts": 1_002, "number": 102}
    assert submit.call_args.kwargs["n_target"] == 102


def test_preflight_passes_block_overrides_and_revert_is_no():
    borrower, account, book, cand = _reactive_gate_fixture()
    seen = {}

    def call(to, data, block, overrides=None):
        seen["overrides"] = overrides
        raise ContractLogicError("execution reverted: healthy")
    book._call = call
    with patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch("workers.moonwell_shot.encode_check", return_value=b"check"):
        assert mw._check_liquidatable(book, cand, ts=1_002, number=102) == "no"
    assert seen["overrides"] == {"time": hex(1_002), "number": hex(102)}


def test_call_with_overrides_uses_raw_eth_call_and_maps_errors(monkeypatch):
    from services import rpc_protocol_pool as pool
    reqs = []

    class W3:
        class provider:
            @staticmethod
            def make_request(method, params):
                reqs.append((method, params))
                if len(reqs) == 1:
                    return {"result": "0x" + "00" * 31 + "01"}
                return {"error": {"code": 3, "message": "execution reverted: healthy"}}
    monkeypatch.setattr(pool, "get_protocol_w3", lambda: W3)
    monkeypatch.setattr(config, "MOONWELL_RPC_MAX_RPS", 1000.0)
    call = mw._call()
    ov = {"time": "0x3ea"}
    assert call("0x" + "aa" * 20, b"\x01", "latest", overrides=ov) == bytes(31) + b"\x01"
    assert reqs[0][0] == "eth_call" and reqs[0][1][1:] == ["latest", {}, ov]
    try:
        call("0x" + "aa" * 20, b"\x01", "latest", overrides=ov)
        raise AssertionError("revert must raise")
    except ContractLogicError:
        pass


# ── L4: курсор логов (снимок набора адресов) ──────────────────────────────────

def _seed(path, block, live, dead=()):
    import gzip
    import json
    with gzip.open(path, "wt") as f:
        json.dump({"block": block, "live": list(live), "dead": list(dead)}, f)


def test_book_compact_roundtrip_through_seed_compact(tmp_path):
    from services.moonwell_book import MoonwellBook
    b = MoonwellBook(lambda *a, **k: b"")
    b.accounts = {"0x" + "11" * 20: AccountState(a="0x" + "11" * 20)}
    b.dead = {"0x" + "22" * 20, "0x" + "11" * 20}           # проснувшийся — только в live
    p = str(tmp_path / "st.json.gz")
    MoonwellBook.write_compact(p, b.compact(500))
    b2 = MoonwellBook(lambda *a, **k: b"")
    assert b2.seed_compact(p) == (1, 1, 500)
    assert set(b2.accounts) == {"0x" + "11" * 20} and b2.dead == {"0x" + "22" * 20}


def test_seed_path_takes_fresher_snapshot_and_falls_back_on_garbage(tmp_path, monkeypatch, capsys):
    seed, st = str(tmp_path / "seed.json.gz"), str(tmp_path / "st.json.gz")
    _seed(seed, 100, ["aa" * 20])
    monkeypatch.setattr(config, "MOONWELL_SEED_PATH", seed)
    monkeypatch.setattr(config, "MOONWELL_STATE_PATH", st)
    assert mw._seed_path() == seed                          # снимка нет
    _seed(st, 90, ["aa" * 20])
    assert mw._seed_path() == seed                          # снимок старше посева
    _seed(st, 200, ["aa" * 20])
    assert mw._seed_path() == st
    open(st, "wb").write(b"not gzip")
    assert mw._seed_path() == seed
    assert "unreadable" in capsys.readouterr().out
    monkeypatch.setattr(config, "MOONWELL_STATE_PATH", "")
    assert mw._seed_path() == seed


def test_state_saved_only_when_caught_up_and_at_cursor(tmp_path, monkeypatch):
    import gzip
    import json
    from services.moonwell_book import MoonwellBook
    st = str(tmp_path / "st.json.gz")
    monkeypatch.setattr(config, "MOONWELL_STATE_PATH", st)
    monkeypatch.setattr(config, "MOONWELL_STATE_SAVE_SEC", 300)
    b = MoonwellBook(lambda *a, **k: b"")
    b.accounts = {"0x" + "11" * 20: AccountState(a="0x" + "11" * 20)}
    state = mw.WorkerState(last_log_block=777)
    started = []
    monkeypatch.setattr(mw.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=lambda: (started.append(1), target())))
    monkeypatch.setitem(mw._stats, "lag", 5)
    mw._save_state_async(b, state, 1000.0)
    assert not started                                      # отстаём — курсор не пишем
    monkeypatch.setitem(mw._stats, "lag", 0)
    mw._save_state_async(b, state, 1000.0)
    assert started and json.load(gzip.open(st, "rt"))["block"] == 777
    state.last_log_block = 900
    mw._save_state_async(b, state, 1100.0)                  # раньше SAVE_SEC — не пишем
    assert json.load(gzip.open(st, "rt"))["block"] == 777 and not state.state_inflight
    mw._save_state_async(b, state, 1400.0)
    assert json.load(gzip.open(st, "rt"))["block"] == 900


def test_call_retries_internal_error_and_block_not_found_on_rotated_provider(monkeypatch):
    # 20.10: ночью 1 433 tick error -32603 «Internal error» + -32001 «block not found» — без ротации.
    from services import rpc_protocol_pool

    for err in ("{'code': -32603, 'message': 'Internal error'}", "{'code': -32001, 'message': 'block not found: 0x3262b5b'}"):
        first = SimpleNamespace(eth=SimpleNamespace(call=Mock(side_effect=RuntimeError(err))))
        second = SimpleNamespace(eth=SimpleNamespace(call=Mock(return_value=b"\x00" * 32)))
        rotated = []
        monkeypatch.setattr(rpc_protocol_pool, "get_protocol_w3", Mock(side_effect=[first, second]))
        monkeypatch.setattr(rpc_protocol_pool, "on_protocol_429", lambda exc, w3: rotated.append(w3))
        monkeypatch.setattr(config, "MOONWELL_CALL_RETRIES", 2)
        assert mw._call()("0xfbb21d0380bee3312b33c4353c8936a0f13ef26c", b"\x12\x34", "latest") == b"\x00" * 32
        assert rotated == [first]


def test_internal_error_with_revert_is_not_transport():
    assert mw._is_transport_error(RuntimeError("{'code': -32603, 'message': 'Internal error'}"))
    assert not mw._is_transport_error(RuntimeError("Internal error: execution reverted"))


def test_protocol_pool_rotates_on_internal_error():
    from services import rpc_protocol_pool as pool
    if len(pool._providers) < 2:
        return
    w3 = pool._providers[0].w3
    before = pool._providers[0].errors
    try:
        assert pool.on_protocol_429(RuntimeError("{'code': -32603, 'message': 'Internal error'}"), w3) is True
        assert pool._providers[0].errors == before + 1
    finally:
        pool._providers[0].errors = before
        pool._providers[0].cooldown_until = 0
