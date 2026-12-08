"""Ревью Moonwell 22.10.2026 (MWRV): логи впереди головы; порог повтора стоящей пыли не снижен.

Покрытие:
  1–2. Газ 0 в роутере и STANDING_MIN 0.001 под PE откатаны 22.10 21:02 (шторм 429, 14 ревертов deadline →
     soft-pause kill switch); газ в роутере вернётся только с лимитом пыли и без счёта в kill switch.
     Тест: порог стоящих под PERIMETER_EXTRA = 5.
  3. -32602 «block range extends beyond current head» (узел логов на блок позади головы) — тихий повтор:
     курсор на месте, счётчик logs_ahead в heartbeat, строки «(cursor retained)» нет; прочие сбои — как было.
"""
from types import SimpleNamespace
from unittest.mock import patch

import config
from test_perimeter_extra_2026_10_22 import _run
from workers import moonwell_worker as mw

class TestStandingMinNotLowered:
    def test_perimeter_extra_keeps_standing_dust_floor(self):
        # MWRV 22.10 21:00: 0.001 под PE → 15 пылевых позиций каждые 30 с, 429 и soft-pause всего движка.
        code = "import json, config\nprint(json.dumps(config.MOONWELL_STANDING_MIN_USD))\n"
        assert _run(code, {"PERIMETER_EXTRA": "0"}) == 5.0
        assert _run(code, {"PERIMETER_EXTRA": "1"}) == 5.0
        assert _run(code, {"PERIMETER_EXTRA": "1", "MOONWELL_STANDING_MIN_USD": "2"}) == 2.0


def _book():
    return SimpleNamespace(tick=lambda _b: (12, 100), log_filter=lambda: {}, dirty=set(), accounts={},
                           tiers=lambda: {"hot": []}, refresh=lambda *_a: None)


class TestLogsAheadOfHead:
    def _run_once(self, exc):
        state = mw.WorkerState(last_log_block=9, last_hot=1000.0, last_full=1000.0)
        with patch("workers.moonwell_worker._reactive"), \
             patch.object(config, "MOONWELL_CATCHUP_BATCHES", 4):
            mw.run_once(_book(), SimpleNamespace(), state=state,
                        log_reader=lambda *_: (_ for _ in ()).throw(exc))
        return state

    def test_ahead_of_head_is_quiet_retry(self, capsys):
        before = mw._stats["logs_ahead"]
        state = self._run_once(RuntimeError("{'code': -32602, 'message': 'block range extends beyond current "
                                            "head block: requested 12, head 11'}"))
        assert state.last_log_block == 9
        assert mw._stats["logs_ahead"] == before + 1
        assert "cursor retained" not in capsys.readouterr().out

    def test_other_failures_still_printed(self, capsys):
        before = mw._stats["logs_ahead"]
        state = self._run_once(RuntimeError("429 Too Many Requests"))
        assert state.last_log_block == 9 and mw._stats["logs_ahead"] == before
        assert "(cursor retained)" in capsys.readouterr().out

    def test_heartbeat_reports_logs_ahead_delta(self, capsys):
        state = mw.WorkerState()
        state.hb_prev = {"logs_ahead": mw._stats["logs_ahead"] - 3}
        state.last_heartbeat = 1000.0
        with patch("workers.moonwell_shot.get_stats", return_value={"would_fire": 0, "skips": {}}):
            mw._heartbeat(state, 1300.0)
        assert "logs_ahead=3" in capsys.readouterr().out


# ── MWRV2 (23.10): газ в роутере Moonwell + лимит пыли за проход, дрейф цели, stale guard ─────────────

from workers import moonwell_shot as shot  # noqa: E402

_WETH = "0x4200000000000000000000000000000000000006"
_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


def _mw_per_unit(excl_gas: bool, router: bool) -> float:
    seen = {}

    def fake_split(coll, loan, redeem, ratio, per_unit, *_a):
        seen["per_unit"] = per_unit
        return {"seized": redeem, "legs": [], "out": 1e6, "gas": 400_000, "paths": 3}

    ml = SimpleNamespace(m="0xml", underlying=_USDC, symbol="USDC")
    mc = SimpleNamespace(m="0xmc", underlying=_WETH, symbol="WETH")
    pair = {"m_loan": "0xml", "m_coll": "0xmc", "loan_sym": "USDC", "coll_sym": "WETH",
            "quote": {"repay": 100_000, "redeem": 44 * 10 ** 12}, "p_loan": 1e30, "p_coll": 2500e18, "n_assets": 2}
    with patch.object(config, "PROFIT_GATE_EXCL_GAS", excl_gas), patch.object(config, "MOONWELL_ROUTER_EXCL_GAS", router), \
         patch("core.adapters.morpho_v5_router.plan_split", side_effect=fake_split):
        pl = shot.plan(pair, {"0xml": ml, "0xmc": mc}, get_state=lambda *_: None, now=0.0, gas_gwei=0.01, eth_usd=2500.0)
    assert pl["gas_usd"] > 0                     # учёт газа в плане честный при любом флаге
    return seen["per_unit"]


class TestRouterGasMoonwell:
    def test_on_only_with_both_flags(self):
        assert _mw_per_unit(True, True) == 0.0
        assert _mw_per_unit(True, False) > 0     # откат MOONWELL_ROUTER_EXCL_GAS=0
        assert _mw_per_unit(False, True) > 0     # вне PE — как было

    def test_morpho_router_untouched(self):
        import inspect
        from core.adapters import morpho_adapter
        src = inspect.getsource(morpho_adapter)
        assert "repaid_per_coll, _per_unit(base_gwei),\n" in src
        assert "PROFIT_GATE_EXCL_GAS else _per_unit(base_gwei)" not in src


def _arm(kind: str, ts_target: int):
    pl = {"est_usd": 1.0, "repay": 10, "legs": [], "gas": 100_000}
    pair = {"m_loan": "0x" + "01" * 20, "m_coll": "0x" + "02" * 20, "coll_sym": "WETH", "loan_sym": "USDC",
            "p_loan": 1e30}
    with patch.object(config, "MOONWELL_STALE_GUARD", True), patch.object(config, "MOONWELL_MIN_PROFIT_USD", 0.001), \
         patch("workers.moonwell_shot.encode_liquidate", return_value=b"\x00"), \
         patch("workers.moonwell_shot._sign_series", return_value=["signed"]) as sign:
        out = shot._arm_planned({"borrower": "0x" + "33" * 20}, pl, pair, {}, 0, mode="live", kind=kind,
                                t_sends=[0.0], ts_target=ts_target, n_target=1)
    return out, sign.called


class TestStaleGuard:
    def test_reactive_past_deadline_not_signed(self):
        import time as _t
        before = shot.get_stats().get("skips", {}).get("stale_target", 0)
        out, signed = _arm("reactive", int(_t.time()) - 20)
        assert out == [] and not signed
        assert shot.get_stats()["skips"]["stale_target"] == before + 1

    def test_reactive_fresh_and_other_kinds_signed(self):
        import time as _t
        assert _arm("reactive", int(_t.time()) + 2)[1]
        assert _arm("ocr2", int(_t.time()) - 20)[1]          # guard только для реактивного пути


def _pass(cands, *, clock_step: float, drift: bool = True, dust_usd: float = 1.0, dust_cap: int = 1):
    """Реактивный проход по нескольким переходам; каждая предпроверка «длится» clock_step с."""
    accounts = {c["borrower"]: SimpleNamespace(borrow={"loan": 1}) for c in cands}
    state = mw.WorkerState()
    state.shortfall = {b: 0 for b in accounts}
    book = SimpleNamespace(markets_block=1000)
    clock = [500.0]

    def preflight(*_a, **_k):
        clock[0] += clock_step
        return "yes"

    with patch.object(config, "MOONWELL_REACTIVE", True), patch.object(config, "MOONWELL_REACTIVE_COOLDOWN_SEC", 0.0), \
         patch.object(config, "MOONWELL_ENABLED", "live"), patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "aa" * 20), \
         patch.object(config, "MOONWELL_REACTIVE_TARGET_DRIFT", drift), patch.object(config, "MOONWELL_DUST_USD", dust_usd), \
         patch.object(config, "MOONWELL_DUST_PER_PASS", dust_cap), \
         patch("workers.moonwell_worker.time.monotonic", side_effect=lambda: clock[0]), \
         patch("workers.moonwell_worker._snapshot", return_value=(accounts, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", return_value=5), \
         patch("workers.moonwell_worker._candidates", return_value=cands), \
         patch("workers.moonwell_worker._check_liquidatable", side_effect=preflight) as chk, \
         patch("workers.moonwell_shot.submit") as submit:
        mw._reactive(book, state, ts=2_000, now=100.0)
    return [c.kwargs for c in submit.call_args_list], [c.kwargs for c in chk.call_args_list]


def _cand(i: int, gross: float) -> dict:
    return {"borrower": "0x" + f"{i:02x}" * 20, "pair": {"gross_usd": gross}, "hf": 0.9}


class TestTargetDrift:
    def test_long_pass_moves_target_with_time(self):
        subs, chks = _pass([_cand(i, 50.0 - i) for i in range(4)], clock_step=3.0)
        # предпроверка k-го кандидата идёт после 3k с → drift k*3//2; подпись — после ещё 3 с
        assert [c["number"] for c in chks] == [1001, 1002, 1004, 1005]
        assert [c["ts"] for c in chks] == [2000, 2002, 2006, 2008]
        assert [s["n_target"] for s in subs] == [1002, 1004, 1005, 1007]
        assert [s["ts_target"] for s in subs] == [2002, 2006, 2008, 2012]
        assert all(s["round_key"][2] == s["n_target"] for s in subs)

    def test_rollback_keeps_head_plus_one(self):
        subs, chks = _pass([_cand(i, 50.0) for i in range(3)], clock_step=3.0, drift=False)
        assert {s["n_target"] for s in subs} == {1001} and {c["number"] for c in chks} == {1001}


class TestDustCap:
    def test_one_dust_per_pass_real_ones_all(self):
        cands = [_cand(1, 40.0), _cand(2, 3.0), _cand(3, 0.2), _cand(4, 0.1), _cand(5, 0.05)]
        subs, chks = _pass(cands, clock_step=0.1)
        assert len(chks) == 3 and len(subs) == 3          # 2 реальные + 1 пыль, остальной пыли нет даже предпроверки

    def test_cap_zero_skips_all_dust_and_off_switch(self):
        cands = [_cand(1, 40.0), _cand(2, 0.2), _cand(3, 0.1)]
        assert len(_pass(cands, clock_step=0.1, dust_cap=0)[0]) == 1
        assert len(_pass(cands, clock_step=0.1, dust_usd=0.0)[0]) == 3   # DUST_USD=0 — лимит выключен
