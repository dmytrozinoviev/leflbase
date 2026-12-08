"""MPO (21.11): свои выстрелы Moonwell/MCV выкл — пуш пропуска только платного (область MVT).
Повод: 12:27 cbBTC 0xb6c9 $214 — бэкран пополнения кэша 0xceb3fe7e в том же блоке (#61 Repay → #62), пуш «не кандидат»."""
from tests.test_mw_tg_2026_10_14 import *  # noqa: F401,F403 — фикстуры и книги того теста
from tests.test_mw_tg_2026_10_14 import _underwater_book, _liq_log


def test_paid_only_suppresses_unpaid_push_keeps_log(sent, monkeypatch, capsys):
    monkeypatch.setattr(config, "MOONWELL_TG_MISSED_PAID_ONLY", True)
    rec = mwtg.on_log(_underwater_book(10 ** 18), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert not rec["paid"] and rec["why"].endswith("— не кандидат")
    assert sent == []
    assert "foreign" in capsys.readouterr().out


def test_paid_only_off_pushes_as_before(sent, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_TG_MISSED_PAID_ONLY", False)
    mwtg.on_log(_underwater_book(10 ** 18), mw.WorkerState(), _liq_log(), head=101, head_ts=1)
    assert len(sent) == 1
