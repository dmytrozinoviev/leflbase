"""PT (15.10): transmit без боевых целей — тень подготовки на прогретых (замер скорости под живой нагрузкой).
Без nonce, без захвата заёмщика, без отправки; флаг выключает."""

import config
from cache import operator_pool as op_pool
from cache.execution_state import is_executing
from workers import morpho_gate, svr_shot
from tests.test_b4b_svr_shot_live_2026_09_28 import _env, _feeds  # noqa: F401  (стенд B4b)
from tests.test_br20_unlock_transmit_shot_2026_10_13 import (  # noqa: F401  (стенд BR20b)
    _ORC_CB, _br20, _put_cbeth, _wire_transmit,
)


class _Sync:
    def submit(self, fn, *a):
        fn(*a)


def _shadow_wiring(monkeypatch):
    monkeypatch.setattr(svr_shot, "_shadow_pool", lambda: _Sync())
    monkeypatch.setattr(morpho_gate, "v5_gas_for_plan", lambda plan: (900_000, 700_000))
    import cache.gas_cache as gc
    monkeypatch.setattr(gc, "get_fire_fee_params_wei",
                        lambda *a, **k: {"maxFeePerGas": 10 ** 9, "maxPriorityFeePerGas": 10 ** 8})
    nonces = []
    monkeypatch.setattr(op_pool, "allocate_nonce_for", lambda op: nonces.append(op) or 1)
    return nonces


def test_healthy_round_runs_shadow_prep_without_sending(monkeypatch, _env, capsys):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env, hf=1.015)
    nonces = _shadow_wiring(monkeypatch)
    svr_shot.transmit_warm_once()
    shot = svr_shot.on_transmit("cbETH", 501, 2740.0, 1)           # HF 1.0099 — боевых целей нет
    assert shot["borrowers"] == [] and shot["live"] == []
    out = capsys.readouterr().out
    assert "[SVR_SHOT] transmit shadow-prep cbETH round=501 n=1/1 tp=" in out
    assert shot.get("tp_ms") == config.SVR_TRANSMIT_REACTIVE_DELAY_MS        # TPS: тень с приоритетом
    assert "steps1=" in out and "plan" in out and "sign" in out
    assert nonces == [] and not is_executing("0xcb1")


def test_shadow_prep_off_by_flag(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "SVR_TRANSMIT_SHADOW_PREP", False, raising=False)
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env, hf=1.015)
    _shadow_wiring(monkeypatch)
    svr_shot.transmit_warm_once()
    svr_shot.on_transmit("cbETH", 501, 2740.0, 1)
    assert "shadow-prep" not in capsys.readouterr().out


def test_live_targets_take_the_real_path_not_shadow(monkeypatch, _env, capsys):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env)
    svr_shot.transmit_warm_once()
    shot = svr_shot.on_transmit("cbETH", 501, 2700.0, 52531717)   # HF 0.99 — боевая цель
    out = capsys.readouterr().out
    assert shot["borrowers"] == ["0xcb1"] and "shadow-prep" not in out
    assert "transmit signed cbETH round=501 1/1" in out and "items=" in out and "prep=" in out
    from cache.execution_state import clear_execution
    clear_execution("0xcb1")


def test_shadow_has_its_own_queue():
    assert svr_shot._shadow_pool() is not svr_shot._tx_pool
