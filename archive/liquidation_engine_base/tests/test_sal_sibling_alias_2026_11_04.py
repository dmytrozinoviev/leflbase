"""
SAL (04.11 03:02:55 cbBTC, раунд 13420 / N* 53486016): tBTC и cbBTC читают один агрегатор 0xe5ec87a3.
Поток флешблоков заводил shot (tBTC, R+1) — номер угадан «последний + 1», — лог того же transmit'а —
(cbBTC, R). Двойник по блоку искался только внутри актива → два shot'а: 12 выстрелов в (tBTC, 13420),
во (cbBTC, 13419) — 0. Разлок пришёл с запечатанным номером 13419: (tBTC, 13419) — запись ПРОШЛОГО
раунда (уже разлочена), (cbBTC, 13419) — пустая. Выстрелы ушли по таймеру через ≈1.8 с, блоком позже;
V6 строил два одинаковых плана по рынку cbBTC/USDC (6 гонок вместо 3).

  SAL1 — лог соседа того же ev_blk — псевдоним shot'а потока, второго shot'а нет.
  SAL2 — разлок с запечатанным номером находит выстрелы текущего раунда (через псевдоним соседа).
  SAL3 — точный ключ указывает на прошедший раунд, псевдонима нет: соседний ±1 по блоку разлока.
  SAL4 — блок разлока неизвестен / вне окна раунда — соседний не трогаем (поздний разлок прошлого раунда).
  SAL5 — V6: второй план того же transmit'а от соседа не строится.
"""
import time

import pytest

import config
import services.flashblocks_feed as fb
from cache import price_cache
from cache.price_cache import update_price
from workers import svr_shot
from workers import v6_batch as v6
from tests.test_b4b_svr_shot_live_2026_09_28 import (  # noqa: F401  (стенд B4b)
    _FakeAdapter, _env, _operator, _put, _wire,
)

B1 = "0x36fe24eb9c4e14af2467c7aa1e1edbf4632f7543"
SIBS = ["cbXRP", "xXRP"]          # пара соседей одного агрегатора (как tBTC+cbBTC)


@pytest.fixture(autouse=True)
def _sal(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", False, raising=False)       # прод: таймер выключен
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", True, raising=False)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: list(SIBS) if a in SIBS else [a])
    direct = []
    monkeypatch.setattr(svr_shot, "_direct", lambda ent, why: direct.append((ent["nonce"], why)))
    monkeypatch.setattr(svr_shot, "_wake", lambda ent: None)
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    with fb._meta_lock:
        fb._meta_bodies.clear()
    yield direct
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()


def _two_rounds(monkeypatch, _env):
    """Прошлый раунд (поток 13419, уже разлочен и прошёл) и текущий: поток (cbXRP, 13420) с выстрелом."""
    _put(_env, B1, debt_usd=80_000)
    op = _operator(232)
    _, ev_block, now = _wire(monkeypatch, _FakeAdapter([op]))
    update_price("cbXRP", 1.52)
    old = {"asset": "cbXRP", "round": 13419, "kind": "round", "unlocked": True, "live": [],
           "t_star": now - 30, "n_star": ev_block - 9, "ev_block": ev_block - 15, "syms": SIBS,
           "borrowers": [], "sources": {"preconf": now - 44}, "planned_at": now - 44}
    svr_shot._shots[("cbXRP", 13419)] = old
    assert svr_shot.on_round("cbXRP", 13420, 1.444, ev_block, 10.0, "preconf", now=now)
    ents = svr_shot.arm_live(("cbXRP", 13420))
    assert len(ents) == 1 and ents[0]["nonce"] == 232
    return ents[0], ev_block, now


def test_sibling_log_round_of_same_block_is_alias(monkeypatch, _env, capsys):
    e, ev_block, now = _two_rounds(monkeypatch, _env)
    assert svr_shot.on_round("xXRP", 13419, 1.444, ev_block, 10.0, "sealed", now=now + 2) is None
    assert ("xXRP", 13419) not in svr_shot._shots
    assert svr_shot._alias[("xXRP", 13419)] == ("cbXRP", 13420)
    assert "xXRP round=13419 sealed = cbXRP round=13420" in capsys.readouterr().out


def test_unlock_with_sealed_number_fires_current_round_via_sibling_alias(monkeypatch, _env, _sal):
    e, ev_block, now = _two_rounds(monkeypatch, _env)
    svr_shot.on_round("xXRP", 13419, 1.444, ev_block, 10.0, "sealed", now=now + 1)
    go = svr_shot.on_unlock("cbXRP", 13419, "preconf")       # scheduler: номер из лога агрегатора
    assert go == [e] and e["go"] and _sal == [(232, "unlock")]
    assert svr_shot._shots[("cbXRP", 13420)]["unlocked"]


def test_stale_exact_key_falls_back_to_neighbour_by_unlock_block(monkeypatch, _env, _sal):
    """Псевдонима нет (лог соседа ещё не пришёл): точный ключ — прошедший раунд, блок разлока в окне 13420."""
    e, ev_block, now = _two_rounds(monkeypatch, _env)
    price_cache.mark_svr_unlock_landed("cbXRP", ev_block + 5, 0.99, now)
    go = svr_shot.on_unlock("cbXRP", 13419, "preconf")
    assert go == [e] and _sal == [(232, "unlock")]
    assert svr_shot._stats["unlock_stale_key"] == 1


@pytest.mark.parametrize("blk_off", [None, -3, +6])     # неизвестен / до transmit'а / в N* и позже
def test_stale_exact_key_without_matching_unlock_block_leaves_neighbour(monkeypatch, _env, _sal, blk_off):
    e, ev_block, now = _two_rounds(monkeypatch, _env)
    with price_cache._applied_oracle_lock:
        price_cache._svr_unlock_landed.pop("cbXRP", None)
    if blk_off is not None:
        price_cache.mark_svr_unlock_landed("cbXRP", ev_block + blk_off, 0.99, now)
    assert svr_shot.on_unlock("cbXRP", 13419, "sealed") == []
    assert not svr_shot._shots[("cbXRP", 13420)]["unlocked"] and not e.get("go")


def test_exact_current_round_already_unlocked_does_not_touch_next(monkeypatch, _env, _sal):
    """Повтор разлока того же раунда (лог после потока) — соседний следующий раунд не разлочивается."""
    e, ev_block, now = _two_rounds(monkeypatch, _env)
    svr_shot.on_unlock("cbXRP", 13420, "preconf")
    nxt = {"asset": "cbXRP", "round": 13421, "kind": "round", "unlocked": False, "live": [],
           "t_star": now + 40, "n_star": ev_block + 20, "ev_block": ev_block + 14, "syms": SIBS,
           "borrowers": [], "sources": {}, "planned_at": now}
    svr_shot._shots[("cbXRP", 13421)] = nxt
    price_cache.mark_svr_unlock_landed("cbXRP", ev_block + 5, 0.99, now)
    svr_shot.on_unlock("cbXRP", 13420, "sealed")
    assert not nxt["unlocked"]


# ── V6 ──────────────────────────────────────────────────────────────────────

def test_v6_second_plan_of_same_transmit_from_sibling_is_skipped(monkeypatch, capsys):
    from tests.test_v6_batch_2026_10_30 import POOL, USDC, _rec
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA3137E5225905E9Ab76EcAa912Afd2F0652",
                        raising=False)
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", False, raising=False)
    monkeypatch.setattr(v6, "_legs_for", lambda rec, s, p: ([(0, [(0, POOL, USDC, b"")])], 150_000))
    monkeypatch.setattr(v6, "_v5_live", lambda: True)
    monkeypatch.setattr(price_cache, "get_applied_oracle_price", lambda s, max_age_s=0: 76453.4936)
    v6._planned_blocks.clear()
    cands = [(f"0x{i:040x}", _rec(), None, 0.99, 100 - i) for i in range(20)]
    base = {"syms": ["tBTC", "cbBTC"], "price": 75710.1, "n_star": 53486016,
            "t_star": time.time() + 10, "ev_block": 53486010}
    v6._on_round({**base, "asset": "tBTC", "round": 13420}, cands)
    v6._on_round({**base, "asset": "cbBTC", "round": 13419}, cands)
    out = capsys.readouterr().out
    assert out.count("[V6] plan ") == 2                      # план + строка отказа
    assert "[V6] plan tBTC round=13420 N*=53486016" in out
    assert "cbBTC round=13419 ev_blk=53486010 — уже есть tBTC round=13420" in out
    assert v6.stats()["skips"].get("sibling_dup") == 1
    v6._on_round({**base, "asset": "cbBTC", "round": 13421, "ev_block": 53486040}, cands)   # другой transmit
    assert "[V6] plan cbBTC round=13421" in capsys.readouterr().out
    v6._planned_blocks.clear()
