"""LC (пролив 29.10 20:42): учёт обязательств полосы — operator_pool.free_balance_wei.

Повод: 0x3F41272b подписал nonce 62–75 подряд; cbADA (nonce 74) получил бюджет от кэша 0.0050 ETH, пока
62–73 тратили газ → в цепи 0.0041 при gasLimit × maxFee 0.0046, nonce полосы стоял на 74 54 с, cbETH
$3 518 (nonce 75) — not_found.

Покрытие:
  1. commit/free: свободный = кэш − обязательства; неизвестный баланс — 0 (fail-open); весь занят — 1.
  2. Снятие: release_if_top / reset (and_above) / uncommit по квитанции; TTL.
  3. Флаг LANE_COMMIT=0 — free = кэш.
  4. Сценарий 29.10: 13 подписей по 0.0003 ETH на 0.0050 → свободного 0.0011 < 0.0046 cbADA.
"""
import time
from unittest.mock import patch

import cache.operator_pool as op

A = "0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B"
E = 10 ** 18


def _reset():
    op._commits.clear()
    op._balances.pop(A.lower(), None)


class _Acc:
    address = A


def test_free_is_balance_minus_commits():
    _reset()
    op.set_balance_wei(A, int(0.005 * E))
    op.commit_spend(A, 62, int(0.001 * E))
    op.commit_spend(A, 63, int(0.002 * E))
    assert op.committed_wei(A) == int(0.003 * E)
    assert op.free_balance_wei(A) == int(0.002 * E)
    op.commit_spend(A, 63, int(0.0005 * E))                    # повтор nonce — перезапись
    assert op.free_balance_wei(A) == int(0.0035 * E)


def test_unknown_balance_fail_open_and_full_is_one():
    _reset()
    op.commit_spend(A, 1, 10 ** 15)
    assert op.free_balance_wei(A) == 0                           # неизвестен
    op.set_balance_wei(A, 10 ** 15)
    op.commit_spend(A, 2, 10 ** 15)
    assert op.free_balance_wei(A) == 1                           # известен и занят


def test_uncommit_paths():
    _reset()
    op.set_balance_wei(A, E)
    for n in (10, 11, 12):
        op.commit_spend(A, n, 100)
    op.uncommit_spend(A, 11)
    assert op.committed_wei(A) == 200
    op.uncommit_spend(A, 10, and_above=True)
    assert op.committed_wei(A) == 0
    st = op._OperatorState(_Acc(), 20)
    with patch.dict(op._registry, {A.lower(): st}):
        n = op.allocate_nonce_for(_Acc())
        op.commit_spend(A, n, 500)
        assert op.release_if_top_for(_Acc(), n)
        assert op.committed_wei(A) == 0
        n = op.allocate_nonce_for(_Acc())
        op.commit_spend(A, n, 500)
        op.commit_spend(A, n + 5, 500)
        op.reset_nonce_for_address(A, n)                       # полоса к цепи — всё выше снято
        assert op.committed_wei(A) == 0


def test_ttl():
    _reset()
    op.set_balance_wei(A, E)
    op.commit_spend(A, 1, 100)
    with patch.object(op.config if hasattr(op, "config") else __import__("config"),
                      "LANE_COMMIT_TTL_SEC", 60.0):
        assert op.committed_wei(A, now=time.time() + 61) == 0


def test_flag_off():
    _reset()
    import config
    op.set_balance_wei(A, E)
    op.commit_spend(A, 1, E // 2)
    with patch.object(config, "LANE_COMMIT", False):
        assert op.free_balance_wei(A) == E
    with patch.object(config, "LANE_COMMIT", True):
        assert op.free_balance_wei(A) == E // 2


def test_proliv_2026_10_29_cbada_not_signable():
    _reset()
    op.set_balance_wei(A, int(0.00504 * E))
    for n in range(62, 74):
        op.commit_spend(A, n, int(0.0003 * E))
    need = 1_184_300 * int(3.876e9)                              # cbADA nonce 74: gasLimit × maxFee
    assert op.free_balance_wei(A) < need                         # раньше бюджет брался от 0.00504
    _reset()
