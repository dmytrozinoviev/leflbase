"""RPC_BUDGET (02.11): счётчик по ключам + суточный потолок с резервом под отправку tx."""
import json

import pytest

import config
from services import rpc_budget as rb

CS2 = "https://base-mainnet.core.chainstack.com/aaaa"
INF3 = "https://base-mainnet.infura.io/v3/bbbb"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RPC_CHAINSTACK_1", "https://base-mainnet.core.chainstack.com/zzzz", raising=False)
    monkeypatch.setattr(config, "RPC_CHAINSTACK_2", CS2, raising=False)
    monkeypatch.setattr(config, "RPC_INFURA_3", INF3, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_SEND_RESERVE_PCT", 20.0, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_STATE_FILE", str(tmp_path / "b.json"), raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_MATRIX_FILE", str(tmp_path / "m.jsonl"), raising=False)
    monkeypatch.setattr(rb, "_tg", lambda t: None)
    rb._label_cache.clear()
    rb._init_prefixes()
    rb._caps.clear()
    rb._day.clear(); rb._warned.clear(); rb._day_key[0] = ""
    rb._win_calls.clear(); rb._win_err.clear(); rb._win_thr.clear(); rb._win_meth.clear()
    rb._st["blocked"] = 0
    yield


def _body(method, n=1):
    one = {"jsonrpc": "2.0", "id": 1, "method": method, "params": []}
    return json.dumps([one] * n if n > 1 else one).encode()


def test_labels_keyed_and_host():
    assert rb.label_of(CS2 + "/") == "cs#2"
    assert rb.label_of(INF3) == "inf#3"
    assert rb.label_of("https://base-mainnet.public.blastapi.io/x") == "base-mainnet.public.blastapi.io"


def test_batch_counts_each_call():
    lab, n, m = rb.admit(CS2, _body("eth_call", 5))
    assert (lab, n, m) == ("cs#2", 5, "batch:eth_call")
    assert rb._day["cs#2"] == 5
    lab, n, m = rb.admit(CS2, None, {"jsonrpc": "2.0", "method": "eth_getLogs"})
    assert n == 1 and m == "eth_getLogs"


def test_cap_keeps_reserve_for_send():
    rb._caps["cs#2"] = 10                       # soft = 8
    for _ in range(8):
        rb.admit(CS2, _body("eth_call"))
    with pytest.raises(rb.BudgetExceeded):
        rb.admit(CS2, _body("eth_call"))        # 9-й обычный — за мягким порогом
    rb.admit(CS2, _body("eth_sendRawTransaction"))
    rb.admit(CS2, _body("eth_sendRawTransaction"))
    with pytest.raises(rb.BudgetExceeded):
        rb.admit(CS2, _body("eth_sendRawTransaction"))   # 11-й — сверх потолка
    assert rb._day["cs#2"] == 10
    assert rb._win_err["cs#2"]["cap"] == 2
    rb.admit(INF3, _body("eth_call"))           # чужая метка без потолка — свободна


def test_day_rolls_over(monkeypatch):
    rb._caps["cs#2"] = 1
    rb.admit(CS2, _body("eth_sendRawTransaction"))
    with pytest.raises(rb.BudgetExceeded):
        rb.admit(CS2, _body("eth_sendRawTransaction"))
    rb._day_key[0] = "1999-01-01"               # «вчера» → новые сутки
    rb.admit(CS2, _body("eth_sendRawTransaction"))
    assert rb._day["cs#2"] == 1


def test_persist_and_load():
    rb.admit(CS2, _body("eth_call", 3))
    rb._save()
    rb._day.clear()
    rb._load()
    assert rb._day["cs#2"] == 3


def test_requests_hook_blocks_before_network(monkeypatch):
    import requests
    calls = []
    orig = requests.Session.request
    monkeypatch.setattr(requests.Session, "request", lambda self, m, u, *a, **k: calls.append(u) or
                        type("R", (), {"status_code": 429})())
    monkeypatch.setattr(rb, "_installed", [False])
    rb._install_hooks()
    try:
        s = requests.Session()
        s.request("POST", CS2, data=_body("eth_call"))
        assert calls == [CS2]
        assert rb._win_err["cs#2"]["429"] == 1
        rb._caps["cs#2"] = 1
        with pytest.raises(requests.exceptions.ConnectionError):
            s.request("POST", CS2, data=_body("eth_call"))
        assert calls == [CS2]                   # заблокированный вызов в сеть не ушёл
        s.request("GET", CS2)                   # не-POST не считается
        assert rb._day["cs#2"] == 1
    finally:
        requests.Session.request = orig


def test_report_line_shows_keyed_top_and_resets():
    rb._caps["cs#2"] = 100
    rb.admit(CS2, _body("eth_call", 2))
    rb.admit("https://base-mainnet.public.blastapi.io/x", _body("eth_getLogs"))
    line = rb.report_line()
    assert "cs#2=2" in line and "day=2/100" in line and "blastapi" in line
    assert "[RPC_BUDGET] top cs#2:" in line and "batch:eth_call=2" in line
    assert rb._win_calls == {}
    assert rb._day["cs#2"] == 2                 # сутки не сбрасываются отчётом


def test_matrix_dump_all_labels(tmp_path):
    rb.admit(CS2, _body("eth_call"))
    rb.admit("https://base-mainnet.public.blastapi.io/x", _body("eth_getLogs", 3))
    rb.report_line()
    rows = [json.loads(l) for l in open(config.RPC_BUDGET_MATRIX_FILE)]
    assert len(rows) == 1
    m = rows[0]
    assert m["calls"]["cs#2"] == 1 and m["calls"]["base-mainnet.public.blastapi.io"] == 3
    assert sum(m["thr"]["base-mainnet.public.blastapi.io"].values()) == 3
    assert m["meth"]["base-mainnet.public.blastapi.io"] == {"batch:eth_getLogs": 3}
