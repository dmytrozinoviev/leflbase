"""H1 (разбор 2026-09-15) — сбой RPC на реплее не имеет права быть вердиктом.

Корень: `_classify_revert` читает причину реверта через eth_call-реплей. Реплей ушёл
на реплику, ещё не видевшую наш блок:

    {'code': -32001, 'message': 'block not found: 0x30f7ddd'}

Строки `block not found` не было в перечне rpc_error-признаков, и вердикт провалился в
`return "revert", reason` в самом хвосте цепочки. Причина при этом была ЧИТАЕМА —
`position is healthy` (проверено реплеем через другой эндпоинт вручную). Каскад
последствий от одной неверной категории:

  • ветка «position is healthy» → not_liquidatable (D1) не срабатывала;
  • generic "revert" не терминален → назначался ретрай в пустоту;
  • `insert_execution` живёт только в `_cold_finalize_revert_final` (после исчерпания
    ретраев) → строки в `executions` не появлялось вовсе;
  • `get_consecutive_reverts`/`get_daily_loss_usd` читают `executions` → kill switch
    ослеп на весь этот класс отказов;
  • `_maybe_detect_competitor` запускается только на not_liquidatable/competitor →
    форензика конкурента не запускалась.

Это третий рецидив одного класса (READINESS #1: gasPrice+maxFeePerGas → -32602; D1),
поэтому дискриминатор здесь положительный: авторитетен только ответ ПРО КОНТРАКТ.
"""

from __future__ import annotations

import pytest

import services.receipt_collector as rc
from core.execution_paths import EXEC_PATH_PROTOCOL_MORPHO

TX = "0x" + "ee" * 32
RECEIPT = {"gasUsed": 234_716, "blockNumber": 51_346_909}

# Ровно то, что отдала отставшая реплика 15.09 (лог Virginia 14:39:24).
LAGGING_REPLICA = "{'code': -32001, 'message': 'block not found: 0x30f7ddd'}"
HEALTHY = (
    "('execution reverted: position is healthy', "
    "'0x08c379a0000000000000000000000000000000000000000000000000000000000000002"
    "00000000000000000000000000000000000000000000000000000000000000013706f7369"
    "74696f6e206973206865616c74687900000000000000000000000000')"
)


class _W3:
    """w3, чей eth.call на реплее падает заданным сообщением (или проходит при None)."""

    def __init__(self, message: str | None, url: str = ""):
        outer = self
        self._message = message
        self.provider = type("_P", (), {"endpoint_uri": url})()

        class _Eth:
            def get_transaction(self, tx_hash):
                return {"to": "0x" + "11" * 20, "data": "0x", "from": "0x" + "22" * 20}

            def call(self, tx, block_identifier=None):
                if outer._message is None:
                    return b""
                raise Exception(outer._message)

        self.eth = _Eth()


@pytest.fixture
def no_alternatives(monkeypatch):
    """Ротации некуда идти — проверяем вердикт по единственному ответу."""
    monkeypatch.setattr(rc, "_receipt_urls", lambda: [])


@pytest.fixture
def endpoints(monkeypatch):
    """Подменяет пул эндпоинтов и Web3-фабрику; возвращает журнал обращений.

    Ни один тест не должен уходить в сеть: `Web3` в модуле — это имя в его
    пространстве имён, так что фабрика подменяется целиком.
    """
    calls: list[str] = []
    answers: dict[str, str | None] = {}

    def _fake_web3(provider):
        url = provider["url"]
        calls.append(url)
        return _W3(answers.get(url, LAGGING_REPLICA), url)

    _fake_web3.HTTPProvider = staticmethod(lambda url, request_kwargs=None: {"url": url})
    monkeypatch.setattr(rc, "Web3", _fake_web3)

    def _configure(urls, per_url_answer=None):
        answers.update(per_url_answer or {})
        monkeypatch.setattr(rc, "_receipt_urls", lambda: list(urls))
        return calls

    return _configure


def _classify(w3, path=EXEC_PATH_PROTOCOL_MORPHO):
    return rc._classify_revert(w3, TX, RECEIPT, path)


# ── Главный пункт: «не смог прочитать» ≠ «техническая поломка» ───────────────────

def test_lagging_replica_is_not_a_revert_verdict(no_alternatives):
    """Регрессия 15.09: `block not found` уходил в generic "revert"."""
    category, reason = _classify(_W3(LAGGING_REPLICA))
    assert category == "rpc_error", "сбой узла объявлен техническим ревертом"
    assert category != "revert"
    assert "replay unavailable" in reason


def test_reason_is_reread_on_another_endpoint(endpoints):
    """Причина была читаема — спросили не ту реплику.

    Это и есть содержательная часть фикса: вердикт `not_liquidatable` (проигранная
    гонка), а не «непонятный реверт».
    """
    calls = endpoints(["https://a.example", "https://b.example"],
                      {"https://b.example": HEALTHY})
    category, reason = _classify(_W3(LAGGING_REPLICA, "https://primary.example"))
    assert category == "not_liquidatable"
    assert "position is healthy" in reason
    assert calls == ["https://a.example", "https://b.example"]


def test_primary_endpoint_is_not_asked_twice(endpoints):
    """Эндпоинт, которым уже читался receipt, из ротации исключён."""
    calls = endpoints(["https://primary.example", "https://b.example"],
                      {"https://b.example": HEALTHY})
    category, _ = _classify(_W3(LAGGING_REPLICA, "https://primary.example"))
    assert category == "not_liquidatable"
    assert "https://primary.example" not in calls


def test_rotation_is_capped(endpoints):
    """Каскад не должен превращаться в N ревертов × весь пул эндпоинтов."""
    calls = endpoints([f"https://e{i}.example" for i in range(8)])
    category, _ = _classify(_W3(LAGGING_REPLICA, "https://primary.example"))
    assert category == "rpc_error"
    # primary уже израсходовал одну попытку из _REPLAY_MAX_ENDPOINTS.
    assert len(calls) == rc._REPLAY_MAX_ENDPOINTS - 1


# ── Контрактный ответ авторитетен сразу ─────────────────────────────────────────

def test_contract_answer_short_circuits_rotation(endpoints):
    """Реальный реверт на первом же узле — лишних запросов быть не должно."""
    calls = endpoints(["https://a.example", "https://b.example"])
    category, _ = _classify(_W3(HEALTHY, "https://primary.example"))
    assert category == "not_liquidatable"
    assert calls == []


def test_bare_revert_data_counts_as_a_contract_answer(no_alternatives):
    """Узел отдал только данные, без строки `execution reverted`.

    Error(string)-селектор — такой же ответ про контракт, как и текст.
    """
    category, _ = _classify(_W3("{'code': 3, 'data': '0x08c379a000000000deadbeef'}"))
    assert category != "rpc_error"


def test_successful_replay_still_reports_other(endpoints):
    """eth_call прошёл: реверта на реплее нет (гонка состояния), категория прежняя."""
    calls = endpoints(["https://a.example"])
    category, reason = _classify(_W3(None, "https://primary.example"))
    assert (category, reason) == ("other", "no revert on replay")
    assert calls == []


# ── Инвариант, ради которого всё затевалось ─────────────────────────────────────

def test_healthy_position_never_feeds_the_kill_switch(no_alternatives):
    """D1 восстановлен: путь `latest`-реплики больше не превращает гонку в поломку.

    core/kill_switch.py исключает из daily technical loss ровно
    not_liquidatable/competitor, а get_consecutive_reverts сбрасывает серию на
    not_liquidatable — но только если категория доехала правильной.
    """
    category, _ = _classify(_W3(HEALTHY))
    assert category in ("not_liquidatable", "competitor")
