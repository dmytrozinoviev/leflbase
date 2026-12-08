"""TGR (06.11.2026): ревью команд TG-бота — /status /vt /morpho /watchlist и учёт пачек V6/VT6/VT2 в batch_results.

Без сети и без БД: db.* и кэши подменены. Проверяем то, что было неправильно до ревью:
  • пачки V6/VT6/VT2 не попадали ни в executions, ни в execution_attempts → /status их не видел;
  • /status: «WBTC $0» (на Base нет фида), ETH контракта вместо полос, не видно стопов VT6/V6;
  • /morpho: liq=$2 / $0 для активов дешевле $10 (cbXRP, cbDOGE);
  • /watchlist для Morpho — копия /morpho;
  • ответ на выключенную команду перечислял 6 команд из меню.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import config
import db.database as dbm
from services import liq_attribution as la
from tg import bot
from workers import v6_batch as v6
from workers import vt2_transmit as v2

from tests.test_ltg_pushes_2026_11_06 import _log, _p, _rc, _st, _v6_env, _vt2_env  # noqa: F401


@pytest.fixture
def replies(monkeypatch):
    out = []
    monkeypatch.setattr(bot, "_reply", lambda chat_id, text: out.append(text))
    return out


@pytest.fixture
def rows(monkeypatch):
    got = []
    monkeypatch.setattr(dbm, "insert_batch_result", lambda d: got.append(dict(d)))
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda *a, **k: None)
    from services import owner_sweep_trigger
    monkeypatch.setattr(owner_sweep_trigger, "kick", lambda *a, **k: None)
    return got


# ── учёт посадок ───────────────────────────────────────────────────────────────

def test_v6_success_recorded(monkeypatch, rows):
    _v6_env(monkeypatch, {})
    v6._tg_result(_st(), [_log("liq", n=3, profit=4_180_000)], 1, 3, {}, {"meta": 2})
    r = rows[-1]
    assert r["ok"] and r["n_liq"] == 3 and r["path"] == "v6_vt" and r["protocol"] == "morpho"
    assert abs(r["profit_usd"] - 4.18) < 1e-9 and r["gas_usd"] >= 0 and r["block"] == 53648724


def test_v6_empty_recorded_with_takers(monkeypatch, rows):
    tk = {"0xa": {"atlas": True, "idx": 2, "block": 53648724, "tx": "0xm"}}
    _v6_env(monkeypatch, tk)
    v6._tg_result(_st(), [_log("skip")], 0, 0, {"none": 1}, None)
    r = rows[-1]
    assert not r["ok"] and r["n_liq"] == 0 and "Atlas" in r["note"]


def test_v6_rpc_failure_note(monkeypatch, rows):
    _v6_env(monkeypatch, None)
    v6._tg_result(_st(), [_log("skip")], 0, 0, {"none": 1}, None)
    assert "сбой RPC" in rows[-1]["note"]


def test_v6_db_failure_does_not_break_push(monkeypatch):
    sent = []
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda text, *a, **k: sent.append(text))

    def boom(_d):
        raise RuntimeError("db down")
    monkeypatch.setattr(dbm, "insert_batch_result", boom)
    _v6_env(monkeypatch, {})
    v6._tg_result(_st(), [_log("skip")], 0, 0, {"none": 1}, None)
    assert sent and "Не взяли" in sent[-1]


def test_vt2_outcomes_recorded(monkeypatch, rows):
    _vt2_env(monkeypatch)
    lq = _log("liq", n=2, profit=7_500_000)
    v2._tg_landed(_p(), _rc([{"topics": lq["topics"], "data": lq["data"]}]), 53649398, 19)
    assert rows[-1]["ok"] and rows[-1]["n_liq"] == 2 and rows[-1]["path"] == "vt2"
    v2._tg_landed(_p("mw"), _rc([], status="0x0"), 53649398, 19)
    assert not rows[-1]["ok"] and rows[-1]["protocol"] == "moonwell" and rows[-1]["note"] == "ревёрт"
    sk = _log("skip")
    v2._tg_landed(_p(), _rc([{"topics": sk["topics"], "data": sk["data"]}]), 53649398, 19)
    assert not rows[-1]["ok"] and "skip" in rows[-1]["note"]


# ── /status и /vt ──────────────────────────────────────────────────────────────

_BATCH = {"n": 3, "ok": 2, "n_liq": 9, "profit_usd": 236.0, "gas_usd": 1.5,
          "by_path": {"v6_vt": {"n": 3, "ok": 2, "n_liq": 9, "profit_usd": 236.0, "gas_usd": 1.5}}}


@pytest.fixture
def status_env(monkeypatch):
    monkeypatch.setattr(dbm, "get_execution_stats", lambda hours=24: {
        "total_attempts": 4, "total_success": 1, "total_reverts": 3, "total_profit": 10.0, "total_gas_lost": 0.5})
    monkeypatch.setattr(dbm, "get_batch_summary", lambda hours=24, protocol=None: dict(_BATCH))
    monkeypatch.setattr(bot, "_moonwell_status_line", lambda: "")
    monkeypatch.setattr(bot, "_morpho_status_line", lambda: "Morpho ↓: 5")
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", True)
    monkeypatch.setattr(config, "V6_VT_ENABLED", True)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fa31" + "0" * 32)
    lane = "0x" + "11" * 20
    monkeypatch.setattr(config, "V6_LANE", lane)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", ())
    from cache import operator_pool as op
    op.set_balance_wei(lane, int(0.0277e18))
    v6._day.update(date="", capped=False)
    return lane


def test_status_counts_batches_and_shows_lanes(status_env, replies, monkeypatch):
    with v6._lock:
        v6._vt_daybook.update(date=time.strftime("%Y-%m-%d", time.gmtime()), gas_usd=1.5, profit_usd=236.0,
                              rounds=3, capped=False)
    bot._cmd_status(1)
    t = replies[-1]
    assert "Пачки V6/VT6/VT2 24ч: посадок 3, взяли 2 (ликвидаций 9)" in t
    assert "Одиночные 24ч: квитанций 4, взяли 1" in t
    assert "Нетто 24ч ≈ $244.00" in t                       # 10 − 0.5 + 236 − 1.5
    assert "V6/VT6 <code>0x111111</code> 0.0277" in t
    assert "WBTC" not in t and "Контракт" not in t
    assert "VT6 ✅" in t and "Denim" in t


def test_status_shows_vt6_stop(status_env, replies, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0)
    with v6._lock:
        v6._vt_daybook.update(date=time.strftime("%Y-%m-%d", time.gmtime()), gas_usd=70.0, profit_usd=0.0,
                              rounds=9, capped=True)
    bot._cmd_status(1)
    assert "⏸ VT6 стоп до 00:00 UTC: чистый убыток $70.00" in replies[-1]
    with v6._lock:
        v6._vt_daybook.update(capped=False, gas_usd=0.0)


def test_vt_lists_recent_landings(status_env, replies, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(dbm, "get_recent_batch_results", lambda limit=8: [
        {"timestamp": datetime(2026, 11, 6, 7, 41), "asset": "cbXRP", "round_id": 2302, "path": "v6_vt", "ok": 1,
         "n_liq": 5, "profit_usd": 196.0, "gas_usd": 0.4, "block": 53600000, "tx_index": 3, "tip_gwei": 25.0,
         "note": None},
        {"timestamp": datetime(2026, 11, 6, 6, 37), "asset": "cbXRP", "round_id": 2300, "path": "v6_vt", "ok": 0,
         "n_liq": 0, "profit_usd": 0.0, "gas_usd": 0.3, "block": 53590000, "tx_index": 40, "tip_gwei": 1.0,
         "note": "• Atlas (tx разлока, idx 2): 4 поз."}])
    bot._cmd_vt(1)
    t = replies[-1]
    assert "✅ 06.11 07:41 cbXRP r2302 v6_vt ликв. 5 $196.00" in t
    assert "↩️ 06.11 06:37 cbXRP r2300" in t and "Atlas (tx разлока" in t
    assert "путь 6 · пачка V6 за metacall" in t


# ── /morpho и /watchlist ───────────────────────────────────────────────────────

def _pos(hf, liq, debt, sym="USDC"):
    return SimpleNamespace(onchain_hf=hf, onchain_hf_at=time.time() - 30, liq_price=liq, debt_amount=debt,
                           debt_symbol=sym)


@pytest.fixture
def mwl(monkeypatch):
    from cache import morpho_watchlist as _mwl
    snap = {"cbXRP": {"0x" + "a1" * 20: _pos(1.004, 2.15, 1200.0)},
            "cbBTC": {"0x" + "b2" * 20: _pos(1.08, 61000.0, 90000.0), "0x" + "b3" * 20: _pos(1.5, 40000.0, 5.0)}}
    monkeypatch.setattr(_mwl, "snapshot", lambda: snap)
    monkeypatch.setattr(_mwl, "count", lambda: 3)
    monkeypatch.setattr(_mwl, "all_assets", lambda: list(snap))
    monkeypatch.setattr(_mwl, "get_positions", lambda a: snap.get(a, {}))
    monkeypatch.setattr(config, "SUPPORTED_PROTOCOLS", ["morpho"])
    return snap


def test_morpho_low_price_format_and_batches(mwl, status_env, replies, monkeypatch):
    monkeypatch.setattr(dbm, "count_active_protocol_borrowers", lambda p: 1234)
    monkeypatch.setattr(dbm, "get_execution_path_summary", lambda hours=24: [])
    bot._cmd_morpho(1)
    t = replies[-1]
    assert "liq=$2.150" in t and "liq=$2 " not in t
    assert "Перепись (active): 1,234" in t and "Пачки V6/VT6/VT2 24ч" in t and "Контракт пачки V6" in t


def test_watchlist_is_not_a_copy_of_morpho(mwl, replies):
    bot._cmd_watchlist(1)
    t = replies[-1]
    assert "Morpho watchlist" in t and "Ближайшие 15" in t and "cbBTC: 2 поз · HF&lt;1.10: 1" in t
    assert "HF скан-воркера: возраст медиана" in t


def test_radar_footer_is_morpho(mwl, replies):
    bot._cmd_radar(1, "")
    assert "свой оракул" in replies[-1] and "Кластеры по ценовым уровням" not in replies[-1]


# ── диспетчер ──────────────────────────────────────────────────────────────────

def test_disabled_command_lists_full_menu(replies, monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_ALLOWED_USER_IDS", [7])
    bot._handle_message(1, 7, "/profit")
    t = replies[-1]
    for c in ("/vt", "/moonwell_shots", "/moonwell_missed", "/denim"):
        assert c in t


def test_vt_is_enabled_and_in_menu():
    assert "vt" in bot._ENABLED_COMMANDS
    menu = {c["command"] for c in bot._BOT_COMMANDS}
    assert menu - {"start"} <= bot._ENABLED_COMMANDS


# ── TGR-VTD: сутки VT6 из БД на старте ─────────────────────────────────────────

@pytest.fixture
def fresh_day():
    with v6._lock:
        v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0, rounds=0, capped=False, restored=0)
    yield
    with v6._lock:
        v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0, rounds=0, capped=False, restored=0)


def test_vt_day_restored_from_db(monkeypatch, fresh_day):
    seen = {}

    def tot(since, paths):
        seen.setdefault("calls", []).append(paths)
        seen.update(since=since, paths=seen["calls"][0])
        return {"n": 2, "profit_usd": 261.27, "gas_usd": 46.5}
    monkeypatch.setattr(dbm, "get_batch_totals_since", tot)
    v6.vt_day_restore()
    d = v6.vt_day()
    assert d["rounds"] == 2 and abs(d["profit_usd"] - 261.27) < 1e-9 and abs(d["gas_usd"] - 46.5) < 1e-9
    assert seen["since"] == time.strftime("%Y-%m-%d", time.gmtime()) + " 00:00:00"
    assert set(seen["paths"]) == {"v6_vt", "v6_nstar", "v6_vt_p4"}
    assert seen["calls"][1] == ("v6_vt_p4",) and v6.vt_day()["p4_loss"] == 0.0     # P4: свой убыток (здесь профит)
    v6.vt_day_add(1.0, 0.0)                         # посадка после старта — поверх восстановленного
    assert abs(v6.vt_day()["gas_usd"] - 47.5) < 1e-9 and v6.vt_day()["rounds"] == 3


def test_vt_stop_survives_restart(monkeypatch, fresh_day):
    pushes = []
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda t, *a, **k: pushes.append(t))
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0)
    monkeypatch.setattr(dbm, "get_batch_totals_since", lambda s, p: {"n": 9, "profit_usd": 0.0, "gas_usd": 70.0})
    v6.vt_day_restore()
    assert v6.vt_day()["capped"] and not v6.vt_budget_ok()
    assert len(pushes) == 1 and "VT6" in pushes[0]


def test_vt_restore_db_failure_is_fail_open(monkeypatch, fresh_day):
    def boom(*_a):
        raise RuntimeError("db down")
    monkeypatch.setattr(dbm, "get_batch_totals_since", boom)
    v6.vt_day_restore()
    assert v6.vt_day()["rounds"] == 0 and v6.vt_budget_ok()


def test_vt_hot_path_does_not_touch_db(monkeypatch, fresh_day):
    def boom(*_a, **_k):
        raise AssertionError("БД на горячем пути")
    monkeypatch.setattr(dbm, "get_batch_totals_since", boom)
    monkeypatch.setattr(dbm, "get_batch_summary", boom)
    v6.vt_day()
    v6.vt_budget_ok()
    v6.vt_day_add(0.1, 0.0)


def test_v6_profit_uses_market_from_topic(monkeypatch, rows):
    """TGR-BF: id рынка — topics[1] (цепь, cbXRP 2302: data = 6, 6, …, …, профит). Второй план с другим usd_raw
    должен считаться по своему рынку, а не по первому плану."""
    from web3 import Web3
    _v6_env(monkeypatch, {})
    st = _st()
    mid2 = "0x" + "e8" * 32
    st["plans"].append({"mid": mid2, "usd_raw": 10 ** 18, "borrowers": ["0xe"]})
    t = "0x" + Web3.keccak(text=v6._T_LIQ).hex().removeprefix("0x")
    data = (6).to_bytes(32, "big") * 2 + bytes(64) + (3 * 10 ** 18).to_bytes(32, "big")
    lg = {"topics": [t, mid2], "data": "0x" + data.hex(), "transactionHash": "0xours",
          "blockNumber": hex(53799561), "transactionIndex": hex(3)}
    v6._tg_result(st, [lg], 1, 6, {}, None)
    assert abs(rows[-1]["profit_usd"] - 3.0) < 1e-9


# ── TGM 06.11: голый «<» в HTML → Telegram 400, ответ терялся молча (/moonwell) ──

def test_sanitize_html_escapes_raw_lt_keeps_tags():
    from tg import notifier
    src = "<b>Moonwell</b> <code>0xab</code> (hot < 1.05, ✅ <90%) HF&lt;1 a & b <i>x</i> <a href=\"u\">l</a>"
    out = notifier.sanitize_html(src)
    assert "hot &lt; 1.05" in out and "&lt;90%" in out
    assert "<b>Moonwell</b>" in out and "<code>0xab</code>" in out and "<i>x</i>" in out
    assert '<a href="u">l</a>' in out
    assert "HF&lt;1" in out and "a &amp; b" in out


def test_all_footers_valid_after_sanitize():
    import re
    from tg import bot, notifier
    allowed = re.compile(r"</?(?:b|i|code|pre|a)\b[^>]*>")
    for cmd in bot._FOOTERS:
        out = allowed.sub("", notifier.sanitize_html(bot._ft(cmd)))
        assert "<" not in out, cmd


def test_send_raw_falls_back_to_plain_on_parse_error(monkeypatch):
    from tg import notifier

    class R:
        def __init__(self, code, desc=""):
            self.status_code, self._d, self.text = code, desc, desc
        def json(self):
            return {"description": self._d}

    sent = []

    class S:
        def post(self, url, json, timeout):
            sent.append(json)
            return R(400, "Bad Request: can't parse entities") if "parse_mode" in json else R(200)

    monkeypatch.setattr(notifier.tg_http, "session", lambda: S())
    monkeypatch.setattr(notifier.time, "sleep", lambda s: None)
    notifier._send_raw("<b>x</b> <bogus", "1")
    assert len(sent) == 2 and "parse_mode" not in sent[1]
