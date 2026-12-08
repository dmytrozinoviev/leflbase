"""MW-TG (14.10.2026): Moonwell в Telegram — пуши и команды, без сети (docs/2026-10_MOONWELL/2026-10-14_MW_TG.md)."""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
from analysis.moonwell_hf import AccountState, MarketState, EXP
from services.moonwell_book import MoonwellBook
from tg import notifier
from workers import moonwell_shot as shot
from workers import moonwell_tg as mwtg
from workers import moonwell_worker as mw

OURS = "0x" + "aa" * 20
OTHER = "0x" + "bb" * 20
BORROWER = "0x" + "01" * 20
M_LOAN = "0x" + "10" * 20
M_COLL = "0x" + "20" * 20


def _w(x) -> str:
    return format(int(x, 16) if isinstance(x, str) else int(x), "064x")


def _liq_log(liquidator=OTHER, borrower=BORROWER, repay=1_000 * 10 ** 6, block=100, idx=2):
    return {"address": M_LOAN, "topics": [shot.LIQUIDATE_BORROW_TOPIC],
            "data": "0x" + _w(liquidator) + _w(borrower) + _w(repay) + _w(M_COLL) + _w(5),
            "transactionHash": "0x" + "cd" * 32, "blockNumber": hex(block), "transactionIndex": hex(idx)}


def _book() -> MoonwellBook:
    b = MoonwellBook(lambda *_a, **_k: b"")
    # USDC 6 dec: price 1e30 = $1; WETH 18 dec: price 2000e18
    b.markets = {M_LOAN: MarketState(m=M_LOAN, symbol="USDC", decimals=6, price=10 ** 30, exchange_rate=2 * 10 ** 14),
                 M_COLL: MarketState(m=M_COLL, symbol="WETH", decimals=18, price=2000 * 10 ** 18,
                                     exchange_rate=2 * 10 ** 26, cf=8 * 10 ** 17)}
    b.close_factor, b.liquidation_incentive = 5 * 10 ** 17, 11 * 10 ** 17
    return b


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(notifier, "_enqueue", lambda text, chat_id=None: out.append(text))
    monkeypatch.setattr(config, "MOONWELL_TG", True)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", OURS)
    notifier._mw_missed_borrower.clear()
    notifier._mw_missed_window[:] = [0.0, 0]
    notifier._mw_missed_held[:] = [0, 0.0]
    notifier._mw_health_bad.clear()
    mwtg._liqs.clear()
    mwtg._verified.clear()
    mwtg._proto_prev.clear()
    shot._entries.clear()
    shot._skip_by_borrower.clear()
    return out


# ── §4.3 пропуск ──────────────────────────────────────────────────────────────

def test_foreign_fresh_liquidation_pushes_missed_with_premium_and_why(sent, capsys):
    rec = mwtg.on_log(_book(), mw.WorkerState(), _liq_log(), head=101, head_ts=1_700_000_000)
    assert rec["repay_usd"] == pytest.approx(1000.0)
    # 1000 × (1.1 × 0.97 − 1) = 67
    assert rec["premium_usd"] == pytest.approx(67.0)
    assert rec["why"] == "не в книге" and not rec["ours"]
    assert len(sent) == 1 and "Пропуск" in sent[0] and "USDC" in sent[0] and "не в книге" in sent[0]
    assert "[MW_TG] liquidation foreign" in capsys.readouterr().out


def test_why_reports_shot_skip_reason(sent):
    shot._skip("low_profit", "", BORROWER)
    rec = mwtg.on_log(_book(), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert rec["why"] == "кандидат, skip low_profit"


def test_catchup_and_ours_and_small_do_not_push(sent, monkeypatch):
    book = _book()
    mwtg.on_log(book, None, _liq_log(block=100), head=100 + config.MOONWELL_TG_MISSED_MAX_AGE_BLOCKS + 1, head_ts=1)
    mwtg.on_log(book, None, _liq_log(liquidator=OURS, borrower="0x" + "02" * 20), head=101, head_ts=1)
    mwtg.on_log(book, None, _liq_log(borrower="0x" + "03" * 20, repay=10 * 10 ** 6), head=101, head_ts=1)  # $0.67
    assert sent == []
    assert [x["ours"] for x in mwtg.liquidations(24 * 365 * 60)] == [False, True, False]


def test_flag_off_logs_but_does_not_push(sent, monkeypatch, capsys):
    monkeypatch.setattr(config, "MOONWELL_TG", False)
    mwtg.on_log(_book(), None, _liq_log(), head=101, head_ts=1)
    assert sent == [] and "[MW_TG] liquidation foreign" in capsys.readouterr().out


def test_cascade_is_capped_and_summarised(sent):
    for i in range(20):
        notifier.notify_mw_missed({"borrower": f"0x{i:040x}", "coll_sym": "WETH", "loan_sym": "USDC",
                                   "repay_usd": 100.0, "premium_usd": 7.0, "liquidator": OTHER,
                                   "block": 1, "tx_index": 0, "why": "x"})
    assert len(sent) == 3
    notifier._mw_missed_window[0] -= 61
    notifier.flush_mw_missed()
    assert len(sent) == 4 and "ещё пропусков: 17" in sent[-1] and "$119" in sent[-1]


def test_same_borrower_is_rate_limited(sent):
    liq = {"borrower": BORROWER, "coll_sym": "WETH", "loan_sym": "USDC", "repay_usd": 1.0, "premium_usd": 9.0,
           "liquidator": OTHER, "block": 1, "tx_index": 0, "why": "x"}
    notifier.notify_mw_missed(liq)
    notifier.notify_mw_missed(liq)
    assert len(sent) == 1


def test_run_once_sees_liquidation_before_book_applies_it(sent):
    order = []
    book = SimpleNamespace(tick=lambda _b: (101, 1_700_000_000), log_filter=lambda: {}, dirty=set(),
                           tiers=lambda: {"hot": []}, refresh=lambda *_a: None, accounts={},
                           apply_log=lambda log: order.append("apply"))
    state = mw.WorkerState(last_log_block=100)
    with patch("workers.moonwell_worker._reactive"), \
         patch.object(mwtg, "on_log", side_effect=lambda *a, **k: order.append("tg")):
        mw.run_once(book, SimpleNamespace(), state=state, log_reader=lambda *_a: [_liq_log(block=101)])
    assert order == ["tg", "apply"]


# ── §4.5 Comptroller ──────────────────────────────────────────────────────────

def test_protocol_change_pushes_once_after_baseline(sent):
    book = _book()
    assert mwtg._check_protocol(book) == []          # база
    assert mwtg._check_protocol(book) == []
    book.seize_paused = True
    book.liquidation_incentive = 108 * 10 ** 16
    ch = mwtg._check_protocol(book)
    assert any("ПАУЗЕ" in c for c in ch) and any("1.1000 → 1.0800" in c for c in ch)
    assert len(sent) == 1 and "Comptroller" in sent[0]


# ── §4.2 сверка раунда ───────────────────────────────────────────────────────

def _entry(status="sent", n=100, tx="0x" + "ee" * 32):
    return {"kind": "ocr2", "borrower": BORROWER, "pair": {"coll_sym": "WETH", "loan_sym": "USDC"},
            "plan": {"est_usd": 12.5}, "status": status, "n_target": n, "round": ("agg", 7), "tx_hash": tx,
            "t_armed": time.time()}


def test_round_verified_once_after_n_star_plus_3(sent):
    shot._entries.append(_entry())
    with patch.object(mwtg, "_safe") as run, patch("threading.Thread") as th:
        th.side_effect = lambda target, args, **k: SimpleNamespace(start=lambda: target(*args))
        mwtg._check_rounds(102)
        assert run.call_count == 0
        mwtg._check_rounds(103)
        mwtg._check_rounds(110)
    assert run.call_count == 1


def test_round_waits_while_signed_and_ignores_shadow(sent):
    shot._entries.append(_entry(status="signed"))
    shot._entries.append({**_entry(), "tx_hash": None, "round": ("agg", 8), "status": "shadow"})
    with patch("threading.Thread") as th:
        mwtg._check_rounds(200)
    th.assert_not_called()


def test_verify_round_push_shows_our_landing_and_winner(sent, capsys):
    tx = "0x" + "ee" * 32
    mwtg._liqs.append({"block": 100, "raw": _liq_log(liquidator=OTHER, block=100, idx=1), "ours": False,
                       "t": time.time(), "premium_usd": 0})
    with patch.object(mwtg, "_receipt", return_value=(101, 7, 1, "Skipped: no debt")):
        mwtg._verify(("agg", 7), [_entry(tx=tx)])
    out = capsys.readouterr().out
    assert "[MW_SHOT] verify N*=100" in out and "@N*+0#1" in out
    assert len(sent) == 1
    msg = sent[0]
    assert "Раунд ocr2" in msg and "N*=100" in msg and "N*+1 #7" in msg and "Skipped: no debt" in msg
    assert "@N*+0#1" in msg and "⚔️" in msg


def test_verify_aborted_shot_is_shown_as_not_sent(sent):
    with patch.object(mwtg, "_receipt") as rc:
        mwtg._verify(("agg", 9), [_entry(status="late")])
    rc.assert_not_called()
    assert "не отправлен (late)" in sent[0] and "никто" in sent[0]


def test_verify_won_counts(sent):
    tx = "0x" + "ee" * 32
    mwtg._liqs.append({"block": 100, "raw": _liq_log(liquidator=OURS, block=100, idx=3), "ours": True,
                       "t": time.time(), "premium_usd": 0})
    before = shot.get_stats()["won"]
    with patch.object(mwtg, "_receipt", return_value=(100, 3, 1, "")):
        mwtg._verify(("agg", 7), [_entry(tx=tx)])
    assert shot.get_stats()["won"] == before + 1 and "🏆" in sent[0] and "мы @N*+0#3" in sent[0]


# ── §4.4 здоровье ─────────────────────────────────────────────────────────────

def test_health_lag_grace_then_bad_then_recovered(sent):
    st = {"lag": 100, "ticks": 1, "err_streak": 0, "feeds_at": 0, "round_dropped": 0}
    seen: dict = {}
    t0 = 1_000_000.0
    mwtg._health(lambda: st, t0 + 10, t0, seen)                       # в grace — молчим
    assert sent == []
    t1 = t0 + config.MOONWELL_TG_GRACE_SEC + 1
    st["ticks"] = 2
    mwtg._health(lambda: st, t1, t0, seen)
    st["ticks"] = 3
    mwtg._health(lambda: st, t1 + config.MOONWELL_TG_LAG_SEC, t0, seen)
    assert len(sent) == 1 and "отставание логов 100" in sent[0]
    st["ticks"] = 4
    mwtg._health(lambda: st, t1 + config.MOONWELL_TG_LAG_SEC + 15, t0, seen)   # всё ещё плохо — без повтора
    assert len(sent) == 1
    st["lag"], st["ticks"] = 0, 5
    mwtg._health(lambda: st, t1 + config.MOONWELL_TG_LAG_SEC + 30, t0, seen)
    assert len(sent) == 2 and sent[-1].startswith("🟢")


def test_health_stall_err_streak_and_queue(sent):
    st = {"lag": 0, "ticks": 7, "err_streak": 0, "feeds_at": 0, "round_dropped": 0}
    seen: dict = {}
    t0 = 1_000_000.0
    mwtg._health(lambda: st, t0, t0 - 10_000, seen)
    mwtg._health(lambda: st, t0 + config.MOONWELL_TG_STALL_SEC + 1, t0 - 10_000, seen)
    assert "не делает проходов" in sent[-1]
    st.update(ticks=8, err_streak=config.MOONWELL_TG_ERR_STREAK, round_dropped=2)
    mwtg._health(lambda: st, t0 + 200, t0 - 10_000, seen)
    texts = "\n".join(sent)
    assert "возобновились" in texts and "тик-ошибки подряд" in texts and "потеряно 2" in texts


# ── §4.7 сутки ────────────────────────────────────────────────────────────────

def test_daily_fires_on_utc_date_change(sent, monkeypatch):
    monkeypatch.setattr(mwtg, "_daily", {"day": "", "prev": {}, "lag_max": 0})
    st = {"rounds": 10, "round_cands": 1, "reactive": 0, "errors": 0}
    mwtg._daily_step(lambda: st, 1_760_400_000.0)        # 14.10.2025 — база
    assert sent == []
    st["rounds"] = 25
    mwtg._daily_step(lambda: st, 1_760_400_000.0 + 86_400)
    assert len(sent) == 1 and "Сутки" in sent[0] and "Раундов OCR2: 15" in sent[0]


# ── §3 команды ────────────────────────────────────────────────────────────────

@pytest.fixture
def replies(monkeypatch):
    from tg import bot
    out = []
    monkeypatch.setattr(bot, "_reply", lambda chat_id, text: out.append(text))
    monkeypatch.setattr(bot, "_mw_attempts", lambda hours=24: [
        {"tx_hash": "0x" + "ee" * 32, "status": "success", "loss_reason": None, "borrower": BORROWER,
         "timestamp": "2026-10-14 10:00:00", "trigger_reason": "mw_ocr2"}])
    return bot, out


def test_moonwell_off(replies, monkeypatch):
    bot, out = replies
    monkeypatch.setattr(config, "moonwell_mode", lambda: "off")
    bot._cmd_moonwell(1)
    assert "отключён" in out[0] and bot._moonwell_status_line() == ""


def test_moonwell_summary_with_book(replies, monkeypatch, sent):
    bot, out = replies
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    book = _book()
    book.accounts[BORROWER] = AccountState(a=BORROWER, assets_in=(M_COLL, M_LOAN),
                                           m_balance={M_COLL: 3 * 10 ** 9}, borrow={M_LOAN: 1_000 * 10 ** 6})
    monkeypatch.setattr(mw, "_book", book)
    monkeypatch.setattr(shot, "_lanes", lambda: [])
    bot._cmd_moonwell(1)
    msg = out[0]
    assert "[LIVE]" in msg and OURS in msg and "счетов 1" in msg and "hot 1" in msg
    assert BORROWER[:6] in msg and "WETH/USDC" in msg and "$1,000" in msg
    assert "выстрелов 1, успех 1" in msg
    assert bot._moonwell_status_line().startswith("🌙 Moonwell LIVE: hot 1")


def test_moonwell_no_book_yet(replies, monkeypatch):
    bot, out = replies
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(mw, "_book", None)
    bot._cmd_moonwell(1)
    assert "не стартовал" in out[0]


def test_moonwell_shots_and_missed(replies, sent):
    bot, out = replies
    shot._entries.append({**_entry(), "tip_wei": 2 * 10 ** 7, "t_fired": time.time()})
    bot._cmd_moonwell_shots(1)
    assert "ocr2" in out[0] and "WETH/USDC" in out[0] and "→ success" in out[0]
    mwtg.on_log(_book(), None, _liq_log(), head=101, head_ts=int(time.time()))
    bot._cmd_moonwell_missed(1)
    assert "чужих 1" in out[1] and "у нас: стреляли ocr2 (sent)" in out[1]


def test_shots_fall_back_to_db_after_restart(replies, sent):
    bot, out = replies
    bot._cmd_moonwell_shots(1)
    assert "Moonwell 1 · OCR2 → success" in out[0]


def test_commands_are_enabled_and_in_menu():
    from tg import bot
    names = {c["command"] for c in bot._BOT_COMMANDS}
    for c in ("moonwell", "moonwell_shots", "moonwell_missed"):
        assert c in bot._ENABLED_COMMANDS and c in names


def test_started_push(sent):
    mwtg.on_started(_book(), src="state", live=1586, dead=10, seed_block=5, aggs=9)
    assert "запущен" in sent[0] and "снимка курсора" in sent[0] and "1,586" in sent[0]


def test_eq_exp_scale():
    assert EXP == 10 ** 18


# ── NC (16.10): кэш рынка залога 0 — флеш не закрыть ─────────────────────────

def _underwater_book(cash_coll: int) -> MoonwellBook:
    b = _book()
    b.markets[M_COLL].cash = cash_coll
    # 1 WETH залога (5e9 mWETH × 2e26/1e18 = 1e18) × cf 0.8 × $2000 = $1600 против долга $1700
    b.accounts[BORROWER] = AccountState(a=BORROWER, assets_in=(M_LOAN, M_COLL),
                                        m_balance={M_COLL: 5 * 10 ** 9}, borrow={M_LOAN: 1_700 * 10 ** 6})
    return b


def test_no_cash_collateral_reason_logged_not_pushed_and_in_daily(sent, capsys):
    book = _underwater_book(0)
    assert book.hf_of(BORROWER) < 1
    rec = mwtg.on_log(book, mw.WorkerState(), _liq_log(), head=101, head_ts=int(time.time()))
    assert rec["no_cash"] and rec["why"].startswith("залог WETH: кэш рынка 0 — флеш не закрыть (HF=0.94")
    assert sent == []                                          # дефолт: без пуша
    assert "кэш рынка 0" in capsys.readouterr().out            # журнал — всегда
    text = mwtg.daily_text(lambda: {}, {})
    assert "из них кэш залога 0 (флеш не закрыть): 1" in text


def test_no_cash_push_flag_on_pushes(sent, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_TG_MISSED_NO_CASH_PUSH", True)
    mwtg.on_log(_underwater_book(0), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert len(sent) == 1 and "кэш рынка 0" in sent[0]


def test_collateral_with_cash_stays_not_candidate(sent):
    rec = mwtg.on_log(_underwater_book(10 ** 18), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert not rec["no_cash"] and rec["why"].endswith("— не кандидат") and len(sent) == 1


def test_dust_cash_collateral_counts_as_no_cash(sent):
    # NCD (25.10): cbETH 0x3ac2… — кэш рынка 2·10⁸ wei, контракт no_cash(5), а было «не кандидат» + пуш $33
    rec = mwtg.on_log(_underwater_book(204_737_024), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert rec["no_cash"] and "кэш рынка 0" in rec["why"] and sent == []
