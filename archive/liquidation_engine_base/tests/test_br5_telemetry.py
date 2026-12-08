"""BR5 (2026-10-04): правда в телеметрии — порт E1 Arbitrum на le-base.

Источник: liquidation_engine_base_v2/docs/2026-10_BASE_PROGRAM/2026-10-04_BR0_BASE_REVIEW_AND_PLAN.md
(F6, §5.6, карточка BR5 в §6.2).

1. `is_atlas` — три исхода: сбой `get_transaction` → NULL + доразметка, а не «открытый промах»;
   без флага ATLAS_TRI_STATE путь байт в байт прежний.
2. Выжимка лога ±30 с вокруг файра в `logs/fires/` (FIRE_LOG_EXTRACT).
"""

import sys
import time

import pytest

import config

ATLAS_EP = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
SOLVER = "0x39b1bc83" + "00" * 16          # неизвестный солвер — адресом Atlas не определяется
BORROWER = "0x" + "cc" * 20


class _Bad:
    class eth:
        @staticmethod
        def get_transaction(h):
            raise RuntimeError("403 Forbidden")


class _AtlasTx:
    class eth:
        @staticmethod
        def get_transaction(h):
            return {"to": ATLAS_EP, "gasPrice": 5_700_000, "input": "0x4317ca01"}


def _log(caller: str = SOLVER, block: int = 51_000_000):
    return {
        "topics": [bytes(32), bytes.fromhex("ab" * 32),
                   bytes(12) + bytes.fromhex(caller[2:]),
                   bytes(12) + bytes.fromhex(BORROWER[2:])],
        "data": (2000 * 10 ** 6).to_bytes(32, "big"),
        "blockNumber": block,
        "transactionHash": "0x" + "ff" * 32,
    }


@pytest.fixture
def md(monkeypatch):
    import services.morpho_discovery as md
    rows: list = []
    monkeypatch.setattr(md.db, "insert_missed_liquidation", lambda d: rows.append(d))
    monkeypatch.setattr(md, "_MISSED_ENABLED", True, raising=False)
    monkeypatch.setattr(md, "_our_addresses", lambda: set())
    monkeypatch.setattr(md, "_acquire_proto_slot", lambda: None)
    monkeypatch.setattr(md, "_market_params_any",
                        lambda mid, w3: {"loanToken": "0x" + "11" * 20,
                                         "collateralToken": "0x" + "22" * 20,
                                         "lltv_wad": int(0.625e18)})
    monkeypatch.setattr(md, "_token_meta_for",
                        lambda addr, w3: ("USDC", 6) if addr.endswith("11" * 4) else ("cbZEC", 8))
    monkeypatch.setattr(md._fetcher_mod, "_loan_price_usd", lambda s: 1.0)
    md._missed_logged.clear()
    md._atlas_recheck.clear()
    for k in md._atlas_recheck_stats:
        md._atlas_recheck_stats[k] = 0
    md._rows = rows
    yield md
    md._atlas_recheck.clear()


# ── 1. is_atlas: три исхода ──────────────────────────────────────────────────────
class TestAtlasTriState:
    def test_flag_off_keeps_old_behaviour(self, md, monkeypatch):
        """Без флага — как было: сбой = «открытый» (0), и сбой закэширован."""
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", False)
        cache: dict = {}
        assert md._tx_router_info(_Bad(), "0xabc", cache) == (None, False, None)
        assert "0xabc" in cache
        monkeypatch.setattr(md, "get_cold_w3", lambda: _Bad())
        assert md._record_missed_liquidations([_log()]) == 1
        assert md._rows[0]["is_atlas"] == 0
        assert md._atlas_recheck == []

    def test_rpc_failure_is_unknown_and_not_cached(self, md, monkeypatch):
        """F6: сбой узла — «не знаю», не «открытый»; кэш не держит сбой, повтор спросит снова."""
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        cache: dict = {}
        assert md._tx_router_info(_Bad(), "0xabc", cache) == (None, None, None)
        assert cache == {}
        assert md._tx_router_info(_AtlasTx(), "0xabc", cache)[1] is True

    def test_failed_row_is_null_and_scheduled(self, md, monkeypatch):
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        monkeypatch.setattr(md, "get_cold_w3", lambda: _Bad())
        assert md._record_missed_liquidations([_log()]) == 1
        row = md._rows[0]
        assert row["is_atlas"] is None
        assert row["competitor"].lower() == SOLVER     # фолбэк на солвера, как до BR5
        assert len(md._atlas_recheck) == 1
        assert md._atlas_recheck_stats["null_written"] == 1

    def test_known_atlas_solver_is_authoritative_without_tx(self, md, monkeypatch):
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        monkeypatch.setattr(md, "get_cold_w3", lambda: _Bad())
        solver = "0xd12810b19b596347a3afac206d3ca65d08594b3f"
        assert md._record_missed_liquidations([_log(caller=solver)]) == 1
        assert md._rows[0]["is_atlas"] == 1
        assert md._atlas_recheck == []

    def test_recheck_resolves_and_writes_router(self, md, monkeypatch):
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        calls: list = []
        monkeypatch.setattr(md.db, "update_missed_atlas_verdict",
                            lambda b, blk, v, router=None, gas_gwei=None:
                            calls.append((b, blk, v, router, gas_gwei)) or 1, raising=False)
        md._schedule_atlas_recheck(BORROWER, 51_000_000, "0x" + "ff" * 32, now=0.0)
        assert md._run_atlas_rechecks(now=30.0, w3=_AtlasTx()) == 0     # ещё не созрела
        assert md._run_atlas_rechecks(now=61.0, w3=_AtlasTx()) == 1
        b, blk, v, router, gas = calls[0]
        assert (b, blk, v) == (BORROWER, 51_000_000, 1)
        assert router.lower() == ATLAS_EP and gas == 0.0057
        assert md._atlas_recheck == []

    def test_recheck_backs_off_then_gives_up_leaving_null(self, md, monkeypatch):
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        monkeypatch.setattr(config, "ATLAS_RECHECK_DELAYS_SEC", (60.0, 300.0, 900.0))
        monkeypatch.setattr(md.db, "update_missed_atlas_verdict",
                            lambda *a, **k: pytest.fail("NULL не должен стать 0/1 без tx"),
                            raising=False)
        md._schedule_atlas_recheck(BORROWER, 51_000_000, "0xdead", now=0.0)
        t = 0.0
        for delay in (60.0, 300.0, 900.0):
            t += delay
            assert md._run_atlas_rechecks(now=t, w3=_Bad()) == 0
        assert md._atlas_recheck == []
        assert md._atlas_recheck_stats["gave_up"] == 1
        assert md._atlas_recheck_stats["scheduled"] == 3

    def test_db_value_mapping(self, monkeypatch):
        import db.database as d
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", False)
        assert d._atlas_db_value({"is_atlas": None}) == 0
        monkeypatch.setattr(config, "ATLAS_TRI_STATE", True)
        assert d._atlas_db_value({"is_atlas": None}) is None
        assert d._atlas_db_value({}) == 0                 # писатель без ключа — как было
        assert d._atlas_db_value({"is_atlas": 1}) == 1
        assert d._atlas_db_value({"is_atlas": 0}) == 0

    def test_tg_missed_shows_unchecked_bucket(self, monkeypatch):
        import tg.bot as bot
        rows = [
            {"borrower": BORROWER, "is_atlas": None, "reason": "not_discovered",
             "collateral_symbol": "cbZEC", "debt_symbol": "USDC", "debt_usd": 100.0},
            {"borrower": BORROWER, "is_atlas": 1, "reason": "not_discovered"},
            {"borrower": BORROWER, "is_atlas": 0, "reason": "not_discovered"},
        ]
        monkeypatch.setattr(bot.db, "get_missed_liquidations_detail", lambda **k: rows)
        out: list = []
        monkeypatch.setattr(bot, "_reply", lambda chat, text: out.append(text))
        bot._cmd_missed_liquidations(1)
        text = out[0]
        assert "❓ Atlas не проверен" in text and "❓:1" in text
        assert "Не в DB: 1" in text                       # NULL не попал в промахи


# ── 2. Выжимка лога файра ────────────────────────────────────────────────────────
class TestFireLog:
    def test_noop_without_flag(self, monkeypatch):
        import services.fire_log as fl
        monkeypatch.setattr(config, "FIRE_LOG_EXTRACT", False)
        before = fl.stats()["marked"]
        fl.mark_fire(1, BORROWER)
        assert fl.stats()["marked"] == before

    def test_extract_keeps_only_window(self, tmp_path):
        import services.fire_log as fl
        fl._ring.clear()
        t0 = time.time()
        fl.feed("before", t0 - 40)
        fl.feed("[SVR_SHOT] live signed", t0 - 2)
        fl.feed("[SNIPER] FIRE 0xcc", t0)
        fl.feed("[RECEIPT] landed", t0 + 10)
        fl.feed("after", t0 + 40)
        p = fl.write_extract(t0, "svr_123/0xcc", BORROWER, "svr_shot", window=30, out_dir=tmp_path)
        body = p.read_text()
        assert "/" not in p.name.split("_", 1)[1]       # id очищен для имени файла
        assert "live signed" in body and "FIRE 0xcc" in body and "landed" in body
        assert "before" not in body and "after" not in body
        assert "lines=3" in body

    def test_tee_logger_feeds_complete_lines(self, tmp_path, monkeypatch):
        from core.logger import _TeeLogger
        got: list = []
        monkeypatch.setattr(sys, "stdout", sys.__stdout__)
        tee = _TeeLogger(tmp_path / "engine.log")
        tee._fire_feed = got.append
        tee.write("[A] one\n[B] tw")
        tee.write("o\n\n")
        assert got == ["[A] one", "[B] two"]
        assert (tmp_path / "engine.log").read_text().count(" | ") == 2

    def test_mark_uses_send_time(self, monkeypatch, tmp_path):
        import services.fire_log as fl
        monkeypatch.setattr(config, "FIRE_LOG_EXTRACT", True)
        monkeypatch.setattr(fl, "_ensure_thread", lambda: None)
        while not fl._marks.empty():
            fl._marks.get_nowait()
        fl.mark_fire(7, BORROWER, "single", t_fire=1000.0)
        assert fl._marks.get_nowait()[0] == 1000.0
