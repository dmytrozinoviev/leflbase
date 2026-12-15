"""tools/retention_probe: план пар, расход, сводка (без сети)."""
from tools.retention_probe import GWEI, bal_slot, summary, trials, worst_cost_wei


def test_trials_and_cost():
    plan = trials([2, 5], [2, 6, 12], 3, [20])
    assert len(plan) == 21 and plan.count((20.0, 6.0)) == 1 and plan.count((5, 12)) == 3
    w = worst_cost_wei(plan, base=5 * 10**6, l1=0)
    assert 21000 * 123 * GWEI < w < 21000 * 123 * GWEI * 1.05          # ≈ сумма чаевых B × 21000


def test_bal_slot_distinct():
    assert bal_slot("0x" + "11" * 20) != bal_slot("0x" + "22" * 20)


def test_summary_counts_only_decided():
    recs = [{"tip": 2, "delay": 2, "outcome": "same_block"}] * 4 + [{"tip": 2, "delay": 2, "outcome": "not_landed"},
            {"tip": 5, "delay": 6, "outcome": "early"}]
    s = summary(recs)
    assert "4/5 (80%)" in s and "✅" in s and "'early': 1" in s


def test_outcome_cases():
    from tools.retention_probe import outcome
    dl = 170
    assert outcome(None, None, None, None, dl) == "trigger_late"
    assert outcome(171, 0, None, None, dl) == "trigger_late"        # триггер после дедлайна B — не вердикт пулу
    assert outcome(150, 3, None, None, dl) == "not_landed"
    assert outcome(150, 3, None, None, dl, b_nonce_moved=True) == "b_unknown"
    assert outcome(150, 3, 150, 4, dl) == "same_block"
    assert outcome(150, 3, 152, 1, dl) == "later"
    assert outcome(150, 3, 150, 2, dl) == "early"
    assert outcome(150, 3, 149, 9, dl) == "early"


def test_summary_shows_errors():
    s = summary([{"tip": 2, "delay": 2, "outcome": "same_block", "sweep": "ok 1"},
                 {"tip": 2, "delay": 2, "outcome": "error", "sweep": "сбой: X"}])
    assert "'error': 1" in s and "сбор с B не прошёл: 1" in s


def test_sweep_ok_flags_invisible_fund():
    from tools.retention_probe import sweep_ok
    assert sweep_ok({"sweep": "ok 123"}) and sweep_ok({"sweep": "нечего: баланс 5"})
    assert not sweep_ok({"sweep": "пусто: долив не виден, ключ в keys_x.json"})
    assert not sweep_ok({"sweep": "сбой: RpcError"})
