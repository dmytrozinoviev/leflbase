"""MG (15.10): газ Moonwell по рынкам заёмщика — форк E1–E4: успех 1.20–2.26M, было 520k + ноги (лимит 819k → OOG)."""
import config


def _gas(n, legs=0):
    return config.MOONWELL_GAS_CORE + config.MOONWELL_GAS_PER_MARKET * n + legs


def test_limit_covers_fork_measurements():
    # (рынков, ноги свопа≈, измеренный газ успеха)
    for n, legs, used in ((2, 150_000, 1_196_742), (8, 300_000, 2_263_609), (8, 300_000, 2_103_278)):
        limit = min(config.MOONWELL_GAS_LIMIT_MAX, int(_gas(n, legs) * 1.3))
        assert limit >= used * 1.1, (n, limit, used)


def test_oog_case_0224_now_covered():
    assert int(_gas(7, 110_000) * 1.3) > 819_000 * 2          # 0xf84eb813: 7 рынков, нужно ≥ 0.8M на пропуск


def test_pair_carries_n_assets():
    import inspect
    import workers.moonwell_shot as ms
    assert '"n_assets": len(' in inspect.getsource(ms)
