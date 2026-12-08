"""Readiness №10 (fixplan 2026-08-14) — замена транзакции (RBF) и отмена обречённого файра.

Ставка считается один раз, при подписи. До этого фикса перебитая ставка означала: tx висит
с занятым nonce и включается проигравшей, платя за газ полным путём (на Base $30–60 при
конкурентном tip'е). Здесь закреплены три вещи:

  • правило замены geth соблюдается (бамп ≥10% И по tip, И по maxFee) и не выходит за
    аварийный cap GAS_TIP_MAX_WEI;
  • двойного исполнения быть не может — у замены ТОТ ЖЕ nonce;
  • проигранная гонка вытесняется отменой на 21k газа, а не доезжает до реверта.

Механизм по умолчанию ВЫКЛЮЧЕН (см. config.MORPHO_RBF_ENABLED) — включать после
readiness №2, когда операторы вообще смогут подписать поднятую ставку.
"""

from __future__ import annotations

import asyncio

import pytest

import config
import workers.morpho_rbf as rbf

BORROWER = "0x" + "ab" * 20
OPERATOR = "0x" + "cd" * 20
NONCE = 42
TX = {"to": "0x" + "11" * 20, "data": b"\xde\xad", "gas": 1_400_000,
      "nonce": NONCE, "chainId": 8453, "type": 2,
      "maxFeePerGas": 10_000_000, "maxPriorityFeePerGas": 2_000_000}


class _Signed:
    def __init__(self, tx):
        self.tx = tx
        self.raw_transaction = b"\x02raw"


class _Operator:
    address = OPERATOR

    def __init__(self):
        self.signed = []

    def sign_transaction(self, tx):
        self.signed.append(tx)
        return _Signed(tx)


def _run(monkeypatch, *, verdict, consumed=False, enabled=True, cancel=True):
    monkeypatch.setattr(config, "MORPHO_RBF_ENABLED", enabled)
    monkeypatch.setattr(config, "MORPHO_RBF_CANCEL", cancel)
    monkeypatch.setattr(config, "MORPHO_RBF_DELAY_SEC", 0.0)
    monkeypatch.setattr(rbf, "_nonce_consumed", lambda op, n: consumed)
    op = _Operator()
    sent: list = []

    async def _bcast(raw):
        sent.append(raw)

    outcome = asyncio.run(rbf.schedule_replacement(
        operator=op, nonce=NONCE, tx=dict(TX), borrower=BORROWER, record={},
        confirm_fn=lambda b, r: (verdict, None, None),
        est_profit=1400.0, broadcast_fn=_bcast,
    ))
    return outcome, op, sent


# ── бамп ставки ──────────────────────────────────────────────────────────────────

def test_bump_satisfies_the_replacement_rule():
    """geth требует ≥10% и по tip, и по maxFee — иначе замена просто не принимается."""
    new = rbf.bump_fees({"maxFeePerGas": 10_000_000, "maxPriorityFeePerGas": 2_000_000})
    assert new["maxPriorityFeePerGas"] >= 2_000_000 * 1.1
    assert new["maxFeePerGas"] >= 10_000_000 * 1.1


def test_bump_never_exceeds_the_emergency_cap(monkeypatch):
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 3_000_000)
    new = rbf.bump_fees({"maxFeePerGas": 10_000_000, "maxPriorityFeePerGas": 2_900_000})
    assert new == {}, "у cap'а бампить нечем — замену слать нельзя, она будет отвергнута"


def test_legacy_fields_are_supported():
    assert rbf.bump_fees({"gasPrice": 1_000_000})["gasPrice"] >= 1_100_000


# ── поведение ────────────────────────────────────────────────────────────────────

def test_disabled_by_default_does_nothing(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=True, enabled=False)
    assert outcome == "disabled" and not op.signed and not sent


def test_still_liquidatable_is_replaced_at_the_same_nonce(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=True)
    assert outcome == "replaced" and len(sent) == 1
    replacement = op.signed[0]
    assert replacement["nonce"] == NONCE, "двойное исполнение возможно только при РАЗНЫХ nonce"
    assert replacement["data"] == TX["data"]
    assert replacement["maxPriorityFeePerGas"] > TX["maxPriorityFeePerGas"]


def test_lost_race_is_cancelled_cheaply(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=False)
    assert outcome == "cancelled" and len(sent) == 1
    cancel = op.signed[0]
    assert cancel["gas"] == 21_000 and cancel["to"] == OPERATOR and cancel["value"] == 0
    assert cancel["nonce"] == NONCE


def test_cancel_can_be_disabled(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=False, cancel=False)
    assert outcome == "skipped:undecided" and not sent


def test_included_tx_is_left_alone(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=True, consumed=True)
    assert outcome == "included" and not sent


def test_unknown_nonce_state_does_nothing(monkeypatch):
    """Не смогли спросить ноду — бездействие безопаснее: отмена могла бы вытеснить
    собственную УСПЕШНУЮ ликвидацию."""
    outcome, op, sent = _run(monkeypatch, verdict=False, consumed=None)
    assert outcome == "skipped:nonce_unknown" and not sent


def test_undecidable_confirm_does_not_fire_anything(monkeypatch):
    outcome, op, sent = _run(monkeypatch, verdict=None)
    assert outcome.startswith("skipped") and not sent


def test_gate_only_schedules_it_behind_the_flag():
    import inspect
    import workers.morpho_gate as mg
    src = inspect.getsource(mg._try_execute_morpho_impl)  # LV: тело гейта за обёрткой сторожа
    assert 'getattr(config, "MORPHO_RBF_ENABLED", False)' in src
    assert config.MORPHO_RBF_ENABLED is False, "по умолчанию выключено до readiness №2"
