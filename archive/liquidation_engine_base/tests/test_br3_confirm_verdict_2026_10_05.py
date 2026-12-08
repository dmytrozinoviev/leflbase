"""BR3 (2026-10-05, BR0 §5.4 F4): вердикт confirm Morpho — свежесть ответа (E2d), отказ подтверждает второй
узел (N2), переспрос (N2b). Флаги off — поведение прежнее, тень и строка [CONFIRM_VERDICT] — в обоих состояниях."""
from __future__ import annotations

import time

import pytest
from eth_abi import encode

import config
import services.morpho_positions_fetcher as mpf
from services import confirm_verdict as cv
from workers import morpho_gate as mg

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x" + "11" * 20
IRM = "0x" + "22" * 20
BORROWER = "0x" + "ab" * 20


def _record() -> dict:
    return {"collateral_symbol": "WETH", "debt_symbol": "USDC",
            "market_id": "0x" + "cd" * 32,
            "market_params": {"loanToken": USDC, "collateralToken": WETH, "oracle": ORACLE,
                              "irm": IRM, "lltv_wad": 86 * 10 ** 16}}


class _Node:
    """Похож на настоящий фетчер (есть _confirm_liquidatable → гейт спрашивает номер блока).
    answers: [(verdict, hf, block)], по одному на вызов; последний повторяется."""
    def __init__(self, name, answers):
        self.name, self.answers, self.calls = name, list(answers), 0

    def _confirm_liquidatable(self, *a, **k):        # маркер настоящего фетчера
        raise AssertionError("не вызывается напрямую")

    def confirm_liquidatable(self, borrower, record, block_tag=None, with_meta=False):
        v, hf, blk = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        state = None if v is None else {"hf": hf, "oracle_price": 1}
        res = (v, 1 if v is not None else None, state, {"block": blk})
        return res if with_meta else res[:3]


class _Legacy:
    """Старая подделка: без номера блока."""
    def confirm_liquidatable(self, borrower, record, block_tag=None):
        return (False, 1, {"hf": 1.005, "oracle_price": 1})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    cv.reset_for_tests()
    monkeypatch.setattr(mg, "_CONFIRM_SPREAD_N", 1)
    monkeypatch.setattr(mg, "_CONFIRM_MAX_ENDPOINTS", 2)
    monkeypatch.setattr(mg, "_shadow_submit", lambda fn: fn())     # тень синхронно
    for k, v in (("MORPHO_CONFIRM_FRESH_GUARD", False), ("MORPHO_CONFIRM_NEG_CONFIRM", False),
                 ("MORPHO_CONFIRM_RECHECK_MS", 0.0), ("MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS", 0),
                 ("MORPHO_CONFIRM_HEAD_MAX_AGE_SEC", 3.0), ("MORPHO_CONFIRM_NEG_HF_MAX", 1.02)):
        monkeypatch.setattr(config, k, v, raising=False)
    mg._rest_rr[0] = 0
    yield
    cv.reset_for_tests()


def _chain(monkeypatch, *nodes):
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [(n.name, n, None) for n in nodes])


# ── фетчер: номер блока в том же eth_call ───────────────────────────────────────────
def test_fetcher_reads_block_number_in_same_multicall(monkeypatch):
    sent = {}

    class _Eth:
        def call(self, tx, block_identifier=None):
            sent["n"] = sent.get("n", 0) + 1
            return b"raw"

    class _W3:
        eth = _Eth()

    def _fake_decode(raw):
        market = encode(["uint128"] * 6, [10 ** 12, 10 ** 12, 10 ** 9, 10 ** 9, 1, 0])
        price = encode(["uint256"], [3000 * 10 ** 24])
        pos = encode(["uint256", "uint128", "uint128"], [0, 10 ** 9, 10 ** 18])
        bn = encode(["uint256"], [52_200_123])
        return [(True, market), (True, price), (True, pos), (True, bn)]

    monkeypatch.setattr(mpf, "decode_aggregate3", _fake_decode)
    f = mpf.MorphoPositionsFetcher.__new__(mpf.MorphoPositionsFetcher)
    f.w3 = _W3()
    f.morpho_address = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
    f.multicall_address = "0xcA11bde05977b3631167028862bE2a173976CA11"
    f._slot = lambda: None
    v, p, st, meta = f.confirm_liquidatable(BORROWER, _record(), with_meta=True)
    assert meta == {"block": 52_200_123} and v is not None and sent["n"] == 1
    assert len(f.confirm_liquidatable(BORROWER, _record())) == 3          # старые вызовы — 3 элемента


# ── голова ───────────────────────────────────────────────────────────────────────────
def test_head_monotonic_and_expires(monkeypatch):
    cv.note_head(100)
    cv.note_head(99)
    assert cv.head_block() == 100 and cv.is_stale(99) and not cv.is_stale(100)
    assert not cv.is_stale(0)                                             # блок неизвестен — не судим
    monkeypatch.setattr(config, "MORPHO_CONFIRM_HEAD_MAX_AGE_SEC", 0.0)
    time.sleep(0.01)
    assert cv.head_block() == 0 and not cv.is_stale(50)                   # источник молчит — как было
    monkeypatch.setattr(config, "MORPHO_CONFIRM_HEAD_MAX_AGE_SEC", 3.0)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS", 1)
    assert not cv.is_stale(99) and cv.is_stale(98)


# ── флаги off: поведение прежнее, тень считает ─────────────────────────────────────────
def test_off_stale_answer_still_decides_and_shadow_counts(monkeypatch):
    cv.note_head(100)
    a = _Node("A", [(False, 1.005, 98)])
    b = _Node("B", [(True, 0.998, 100)])
    _chain(monkeypatch, a, b)
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is False and res[3] == "A"                              # как было: первый решённый
    c = cv.snapshot()["counts"]
    assert c["would_stale"] == 1 and c["stale"] == 0
    assert c["neg"] == 1 and c["would_overrule"] == 1                     # тень спросила B
    assert cv.snapshot()["overruled_by"] == {"A": 1}


def test_off_legacy_fetcher_untouched(monkeypatch):
    cv.note_head(100)
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("L", _Legacy(), None)])
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is False and cv.snapshot()["counts"]["would_stale"] == 0


# ── FRESH_GUARD ───────────────────────────────────────────────────────────────────────
def test_guard_skips_stale_and_takes_fresh(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    cv.note_head(100)
    a = _Node("A", [(False, 1.005, 98)])
    b = _Node("B", [(True, 0.998, 100)])
    _chain(monkeypatch, a, b)
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is True and res[3] == "B"
    assert cv.snapshot()["counts"]["stale"] == 1


def test_guard_all_stale_healthy_stays_refusal(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    cv.note_head(100)
    _chain(monkeypatch, _Node("A", [(False, 1.005, 97)]), _Node("B", [(False, 1.004, 98)]))
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is False and res[3] == "B~stale"                        # самый свежий из устаревших
    assert cv.snapshot()["counts"]["all_stale"] == 1


def test_guard_all_stale_liquidatable_keeps_old_verdict(monkeypatch):
    """Свежего нет — как было: выстрел не отнимается (ошибка стоит предпроверки v5, а не приза)."""
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    cv.note_head(100)
    _chain(monkeypatch, _Node("A", [(True, 0.99, 97)]), _Node("B", [(None, 0, 0)]))
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is True and res[3] == "A~stale"


def test_guard_stale_pending_liq_on_svr_never_becomes_fallback(monkeypatch):
    """H2-1(b): pending «ликвидируема» на SVR-паре не становится вердиктом и через запасной ответ BR3."""
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    monkeypatch.setattr(mg, "_svr_legs", lambda rec: ["WETH"])
    monkeypatch.setattr(mg, "_preconf_cb_open", lambda: False)
    cv.note_head(100)
    pre = _Node("preconf", [(True, 0.99, 95)])
    a = _Node("A", [(False, 1.004, 98)])
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", pre, "pending"), ("A", a, None)])
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is False and res[3] == "A~stale"


def test_guard_recheck_gets_fresh_answer(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RECHECK_MS", 1.0)
    cv.note_head(100)
    a = _Node("A", [(False, 1.005, 99), (True, 0.998, 100)])
    b = _Node("B", [(False, 1.005, 99)])
    _chain(monkeypatch, a, b)
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is True and a.calls == 2
    c = cv.snapshot()["counts"]
    assert c["all_stale"] == 1 and c["recheck_ok"] == 1


# ── NEG_CONFIRM ───────────────────────────────────────────────────────────────────────
def test_neg_overruled_by_second_node(monkeypatch, capsys):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", True)
    _chain(monkeypatch, _Node("A", [(False, 1.0004, 0)]), _Node("B", [(True, 0.9991, 0)]))
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is True and res[3] == "B(overrule A)" and res[2]["hf"] == 0.9991
    assert cv.snapshot()["counts"]["overruled"] == 1
    assert "отказ снят вторым узлом" in capsys.readouterr().out


@pytest.mark.parametrize("second,outcome", [((False, 1.0003, 0), "confirmed"), ((None, 0, 0), "unconfirmed")])
def test_neg_confirmed_or_unconfirmed_keeps_refusal(monkeypatch, second, outcome):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", True)
    _chain(monkeypatch, _Node("A", [(False, 1.0004, 0)]), _Node("B", [second]))
    res = mg._confirm_sync(BORROWER, _record())
    assert res[0] is False and res[3] == "A"
    assert cv.snapshot()["counts"][outcome] == 1


def test_neg_beyond_max_endpoints_and_skips_far_healthy(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", True)
    monkeypatch.setattr(mg, "_CONFIRM_MAX_ENDPOINTS", 1)
    a, b = _Node("A", [(False, 1.0004, 0)]), _Node("B", [(True, 0.999, 0)])
    _chain(monkeypatch, a, b)
    assert mg._confirm_sync(BORROWER, _record())[0] is True              # второй узел — за пределом MAX_ENDPOINTS
    cv.reset_for_tests()
    far = _Node("F", [(False, 1.30, 0)])
    c2 = _Node("C", [(True, 0.999, 0)])
    _chain(monkeypatch, far, c2)
    assert mg._confirm_sync(BORROWER, _record())[0] is False and c2.calls == 0
    assert cv.snapshot()["counts"]["neg"] == 0


def test_neg_second_stale_is_unconfirmed(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", True)
    cv.note_head(100)
    _chain(monkeypatch, _Node("A", [(False, 1.0004, 100)]), _Node("B", [(True, 0.999, 98)]))
    assert mg._confirm_sync(BORROWER, _record())[0] is False
    assert cv.snapshot()["counts"]["unconfirmed"] == 1


# ── строка метрики ─────────────────────────────────────────────────────────────────────
def test_drain_line_in_both_states(monkeypatch):
    assert cv.drain_line() is None                                         # событий нет — строки нет
    cv.note_head(100)
    _chain(monkeypatch, _Node("A", [(True, 0.99, 100)]))
    mg._confirm_sync(BORROWER, _record())
    line = cv.drain_line()
    assert line.startswith("[CONFIRM_VERDICT]") and "answers=1" in line
    assert "fresh_guard=off" in line and "neg_confirm=off" in line and "head=100" in line
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", True)
    mg._confirm_sync(BORROWER, _record())
    assert "fresh_guard=on" in cv.drain_line()


def test_scheduler_feeds_the_head():
    import inspect
    import workers.svr_apply_scheduler as sched
    assert "_note_confirm_head(head)" in inspect.getsource(sched.svr_apply_scheduler)
