"""CSK (30.10): второй ключ Chainstack — у первого с 29.10 20:39 кончилась месячная квота (403 -32005)."""
import pytest

from services import chainstack_failover as csk

K1 = "https://base-mainnet.core.chainstack.com/aaaa1111"
K2 = "https://base-mainnet.core.chainstack.com/bbbb2222"


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(csk, "_keys", [K1, K2])
    monkeypatch.setattr(csk, "_st", {"active": 0, "rewrites": 0, "switches": 0, "probe_err": 0, "since": 0.0})


def test_active_primary_leaves_primary_urls():
    assert csk.rewrite(K1) == K1
    assert csk.rewrite("https://base.drpc.org") == "https://base.drpc.org"


def test_quota_switch_rewrites_primary_to_secondary(monkeypatch):
    csk._switch(1, "квота #1")
    assert csk.rewrite(K1) == K2
    assert csk.rewrite(K1 + "/") == K2 + "/"
    assert csk.rewrite(K2) == K2
    assert csk._st["rewrites"] == 2


def test_started_on_secondary_switch_back_to_primary():
    csk._st["active"] = 1                  # config уже подставил #2 в пулы
    csk._switch(0, "#1 снова отвечает")
    assert csk.rewrite(K2) == K1


def test_without_second_key_no_rewrite(monkeypatch):
    monkeypatch.setattr(csk, "_keys", [])
    assert csk.rewrite(K1) == K1


class _Resp:
    def __init__(self, body):
        self._b = body.encode()

    def read(self, n=-1):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.mark.parametrize("body,verdict", [
    ('{"jsonrpc":"2.0","id":1,"result":"0x32d46cb"}', "ok"),
    ('{"jsonrpc":"2.0","id":1,"error":{"code":-32005,"message":"You\'ve reached your monthly quota of '
     'Request Units (RUs)."}}', "quota"),
    ('{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"header not found"}}', "error"),
])
def test_classify(monkeypatch, body, verdict):
    monkeypatch.setattr(csk.urllib.request, "urlopen", lambda req, timeout=0: _Resp(body))
    assert csk.classify(K1) == verdict


def test_classify_http_403_quota(monkeypatch):
    import io
    import urllib.error

    def _raise(req, timeout=0):
        raise urllib.error.HTTPError(K1, 403, "Forbidden", {}, io.BytesIO(
            b'{"error":{"code":-32005,"message":"You\'ve reached your monthly quota of Request Units"}}'))
    monkeypatch.setattr(csk.urllib.request, "urlopen", _raise)
    assert csk.classify(K1) == "quota"


def test_classify_network_error(monkeypatch):
    def _raise(req, timeout=0):
        raise TimeoutError("timed out")
    monkeypatch.setattr(csk.urllib.request, "urlopen", _raise)
    assert csk.classify(K1) == "error"


def test_requests_hook_rewrites(monkeypatch):
    import requests
    seen = []
    monkeypatch.setattr(requests.Session, "request", lambda self, m, url, *a, **k: seen.append(url))
    monkeypatch.setattr(csk, "_installed", [False])
    csk._install_hooks()
    csk._st["active"] = 1
    requests.Session().request("POST", K1)
    assert seen == [K2]
