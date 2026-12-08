"""MGT (09.11.2026): хвост пути 8 — выпавшие из головной пачки второй tx (nonce+1, низкий tip); MGA — V2 = наш."""
from __future__ import annotations

from eth_abi import decode

import config
from cache import operator_pool as op_pool
from tests.test_mw_gov_2026_10_17 import QUEUE_TX, _book, _liq_log, sent  # noqa: F401 — фикстура
from tests.test_mw_gov_fire_2026_10_27 import EXEC_TYPES, V2, _shot, lane  # noqa: F401 — фикстура
from workers import moonwell_gov_fire as gfire
from workers import moonwell_tg as mwtg
from workers import moonwell_worker as mw

BIG, SMALL, DUST = "0x" + "b1" * 20, "0x" + "5a" * 20, "0x" + "d0" * 20
ETA = 1793051417


def _decode(raw):
    import rlp
    f = rlp.decode(raw[1:])
    return int.from_bytes(f[1], "big"), int.from_bytes(f[2], "big"), decode(EXEC_TYPES, f[7][4:])


def _plan(shots):
    return lambda book, victims, prices, ts, detail=None: (list(shots), {})


def test_dropped_shots_go_to_tail_after_head(lane, monkeypatch):
    nonces = iter([7, 8])
    monkeypatch.setattr(op_pool, "allocate_nonce_for", lambda op: next(nonces))
    # голова по ~0.8 gwei: SMALL $3 при 1.5M газа (≈$3.1) выпадает; хвост по 0.3 gwei — окупается; пыль $0.1 — нет
    shots = [_shot(BIG, 160.0, 2_000_000), _shot(SMALL, 3.0, 1_500_000), _shot(DUST, 0.1, 1_500_000)]
    monkeypatch.setattr(gfire, "plan_shots", _plan(shots))
    e = gfire.fire(_book(), {"key": QUEUE_TX, "eta": ETA, "vaa": "0x01"}, [{"a": BIG}], {})
    assert e is not None and e["shots"] == [BIG]
    t = e["tail"]
    assert t is not None and lane == [e, t] and t["shots"] == [SMALL] and t["nonce"] == 8
    assert t["t_send"] == e["t_send"] + config.MOONWELL_GOV_TAIL_DELAY_SEC and t["round"].startswith("gov_tail:")
    nonce, tip, (vaa, deadline, rows) = _decode(t["raw_tx"])
    assert nonce == 8 and vaa == b"\x01vaa" and deadline == ETA + config.MOONWELL_GOV_TAIL_DEADLINE_SEC
    assert [r[2] for r in rows] == [SMALL] and tip <= int(config.MOONWELL_GOV_TAIL_TIP_GWEI * 1e9)
    # хвост не берёт баланс, зарезервированный головой
    assert e["cost_wei"] + t["cost_wei"] <= 5 * 10 ** 15


def test_tail_skipped_when_nonce_not_next(lane, monkeypatch):
    shots = [_shot(BIG, 160.0, 2_000_000), _shot(SMALL, 3.0, 1_500_000)]
    monkeypatch.setattr(gfire, "plan_shots", _plan(shots))                # фикстура: nonce всегда 7
    e = gfire.fire(_book(), {"key": QUEUE_TX, "eta": ETA}, [{"a": BIG}], {})
    assert e is not None and e["tail"] is None and lane == [e]


def test_tail_off_flag(lane, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_TAIL", False)
    nonces = iter([7, 8])
    monkeypatch.setattr(op_pool, "allocate_nonce_for", lambda op: next(nonces))
    monkeypatch.setattr(gfire, "plan_shots", _plan([_shot(BIG, 160.0, 2_000_000), _shot(SMALL, 3.0, 1_500_000)]))
    e = gfire.fire(_book(), {"key": QUEUE_TX, "eta": ETA}, [{"a": BIG}], {})
    assert e["tail"] is None and lane == [e]


def test_v2_liquidator_counts_as_ours(sent, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_GOV_CONTRACT", V2)
    log = _liq_log()
    rec0 = mwtg.on_log(_book(), mw.WorkerState(), log, head=200, head_ts=1)
    liq = rec0["liquidator"] if rec0 else None
    assert liq is not None
    monkeypatch.setattr(config, "MOONWELL_GOV_CONTRACT", liq)
    rec = mwtg.on_log(_book(), mw.WorkerState(), _liq_log(tx="0x" + "77" * 32), head=200, head_ts=1)
    assert rec["ours"] is True
