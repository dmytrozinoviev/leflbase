"""
MT / MV (02.11 19:34, cbHYPE round 2318, блок 53429363): единственную цель 0xceBA234E Atlas ликвидировал в
транзакции разлока (idx 105, адрес в её calldata). Путь 4 выстрелил через 40 мс с гоночной ставкой 1.77 gwei
(idx 123, MorphoSkipped, $0.29), путь 6 — 3 выстрела гонки V6 (skip=none).

  MT — путь 4: цель в calldata metacall → не гонка, ставка ≤ MORPHO_META_TAIL_TIP_GWEI (не пропуск: FP 2/83).
  MV — путь 6: все цели пачки в calldata → гонку V6 не шлём.
"""
import time

import pytest

import config
import services.flashblocks_feed as fb
import workers.morpho_gate as mg
from cache import price_cache as pc
from workers import v6_batch as v6
from tests.test_proliv_2026_08_31_fixes import _record  # noqa: F401

B = "0x" + "ce" * 20
OTHER = "0x" + "77" * 20


@pytest.fixture(autouse=True)
def _clean():
    with fb._meta_lock:
        fb._meta_bodies.clear()
    yield
    with fb._meta_lock:
        fb._meta_bodies.clear()


def _unlocked(now):
    pc.mark_svr_unlock_landed("WETH", 101, 0.99, ts=now)


# ── MT: путь 4 ────────────────────────────────────────────────────────────────

def test_target_in_metacall_gets_tail_cap_not_race():
    now = time.time()
    _unlocked(now)
    fb.note_metacall("00" + B[2:] + "ff")
    race, cap, label = mg._tip_mode(_record(), now, B)
    assert race is False and cap == int(0.15e9) and label.startswith("meta_tail(")


def test_target_not_in_metacall_stays_race():
    now = time.time()
    _unlocked(now)
    fb.note_metacall("00" + OTHER[2:])
    race, cap, label = mg._tip_mode(_record(), now, B)
    assert race is True and cap is None and "флешблоке" in label


def test_no_metacall_seen_or_flag_off_stays_race(monkeypatch):
    now = time.time()
    _unlocked(now)
    assert mg._tip_mode(_record(), now, B)[0] is True                   # metacall не виден
    fb.note_metacall(B[2:])
    monkeypatch.setattr(config, "MORPHO_META_TAIL_TIP", False, raising=False)
    assert mg._tip_mode(_record(), now, B)[0] is True
    assert mg._tip_mode(_record(), now)[0] is True                      # без заёмщика — как было


# ── MV: путь 6 ────────────────────────────────────────────────────────────────

def _st(plans):
    return {"asset": "cbHYPE", "syms": {"cbHYPE"}, "round": 2318, "n_star": 10, "t_star": time.time() + 0.4,
            "ev_block": 1, "plans": plans, "unlocked_at": time.time(), "post": 0, "sent": [],
            "planned_at": time.time()}


def _plan(mid, borrowers):
    return {"mid": mid, "n": len(borrowers), "gate": 0, "calldata": b"", "gas": 1, "borrowers": borrowers}


def test_v6_race_skipped_when_all_targets_in_metacall(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(p["mid"]) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 2, raising=False)
    fb.note_metacall(B[2:])
    v6._spray(_st([_plan("0xall_meta", [B]), _plan("0xmixed", [B, OTHER])]), standing=False)
    assert sent == ["0xmixed", "0xmixed"]                         # пачка с хвостом — уходит
    out = capsys.readouterr().out
    assert out.count("[V6] race skip cbHYPE round=2318 market=0xall_meta") == 1


def test_v6_race_sent_when_metacall_not_seen_or_flag_off(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(p["mid"]) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 1, raising=False)
    v6._spray(_st([_plan("0xa", [B])]), standing=False)
    assert sent == ["0xa"]
    fb.note_metacall(B[2:])
    monkeypatch.setattr(config, "V6_SKIP_ALL_IN_META", False, raising=False)
    v6._spray(_st([_plan("0xb", [B])]), standing=False)
    assert sent == ["0xa", "0xb"]
