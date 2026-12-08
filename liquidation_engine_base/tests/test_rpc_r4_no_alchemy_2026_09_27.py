"""R4 RPC-ревизии 27.09: Alchemy не используем — ни в одном рабочем пути.

Ловушка (§1.6): пустой WS_ORACLE молча выключал price_feed_loop (`if not WS_ORACLE: return`)
и снимал morpho_ws с супервизора (`main.py`: `_ws_alive = … and bool(WS_ORACLE)`).
Alchemy переведён в карантин по хосту (config._DEAD_RPC_HOSTS) — поэтому все три его
переменные пусты даже при старом серверном `.env`, и оба гейта теперь смотрят на пул WSS.
"""

import asyncio
import inspect

import pytest

import config

ALCHEMY = "base-mainnet.g.alchemy.com"


def test_alchemy_host_is_quarantined(monkeypatch):
    assert ALCHEMY in config._DEAD_RPC_HOSTS
    monkeypatch.setenv("WS_ORACLE", f"wss://{ALCHEMY}/v2/KEY")
    assert config._rpc_env("WS_ORACLE") == ""
    monkeypatch.setenv("RPC_RECEIPT", f"https://{ALCHEMY}/v2/KEY")
    assert config._rpc_env("RPC_RECEIPT") == ""


def test_alchemy_vars_are_empty_after_import():
    for name in ("WS_ORACLE", "RPC_RECEIPT", "RPC_FLASHBLOCKS_PRECONF_WS"):
        assert ALCHEMY not in (getattr(config, name) or ""), name


def test_ws_pool_has_no_alchemy_and_starts_with_chainstack(monkeypatch):
    import services.ws_endpoint_pool as wsp
    monkeypatch.setattr(config, "WS_ORACLE", f"wss://{ALCHEMY}/v2/KEY")   # даже если бы просочился
    monkeypatch.setattr(config, "WS_ORACLE_URLS", "")
    c = wsp.candidates()
    assert not any(ALCHEMY in u for u in c)
    if config.WSS_CHAINSTACK:
        assert c[0] == config.WSS_CHAINSTACK


def test_ws_pool_env_override_drops_alchemy(monkeypatch):
    import services.ws_endpoint_pool as wsp
    monkeypatch.setattr(config, "WS_ORACLE_URLS", f"wss://{ALCHEMY}/v2/K,wss://base.drpc.org")
    assert wsp.candidates() == ["wss://base.drpc.org"]


def test_price_feed_loop_is_not_gated_by_ws_oracle():
    import workers.sniper_oracle as so
    code = "\n".join(l for l in inspect.getsource(so.price_feed_loop).splitlines()
                     if not l.strip().startswith("#"))
    assert "WS_ORACLE" not in code
    assert "_wsp.candidates()" in code


def test_price_feed_loop_reaches_the_pool_with_empty_ws_oracle(monkeypatch):
    """Пустой WS_ORACLE не должен ронять цикл до выбора эндпоинта."""
    import workers.sniper_oracle as so
    import workers.price_worker as pw
    import services.ws_endpoint_pool as wsp
    monkeypatch.setattr(config, "WS_ORACLE", "")
    monkeypatch.setattr(pw, "_module_aggregators", {"WETH": "0x" + "1" * 40})
    picked = []

    def _pick(cands):
        picked.append(list(cands))
        raise RuntimeError("stop")   # дошли до пула — дальше не нужно
    monkeypatch.setattr(wsp, "candidates", lambda: ["wss://example.invalid"])
    monkeypatch.setattr(wsp, "pick", _pick)
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(so.price_feed_loop(None, "0x0"))
    assert picked == [["wss://example.invalid"]]


def test_main_supervises_morpho_ws_by_the_pool():
    import main
    src = inspect.getsource(main)
    i = src.index("_ws_alive = (")
    assert "candidates()" in src[i:i + 200]
    assert 'getattr(_cfg_morpho, "WS_ORACLE"' not in src


def test_confirm_and_receipt_chains_have_no_alchemy():
    import workers.morpho_gate as mg
    import services.receipt_collector as rc
    mg._confirm_fetchers = []
    rc._receipt_urls_cache = []
    try:
        for name, f, _t in mg._get_confirm_fetchers():
            assert name != "Alchemy"
            assert ALCHEMY not in f.w3.provider.endpoint_uri
        assert not any(ALCHEMY in u for u in rc._receipt_urls())
    finally:
        mg._confirm_fetchers = []
        rc._receipt_urls_cache = []


def test_rbf_nonce_check_uses_the_receipt_chain(monkeypatch):
    """Было `RPC_RECEIPT or RPC_NATIVE` — первым шёл Alchemy. Первый отказ → второй узел."""
    import workers.morpho_rbf as rbf
    import services.receipt_collector as rc
    import web3 as _web3
    monkeypatch.setattr(rc, "_receipt_urls", lambda: ["http://a", "http://b", "http://c"])
    tried = []

    class _Eth:
        def __init__(self, url):
            self.url = url

        def get_transaction_count(self, _addr, _tag):
            tried.append(self.url)
            if self.url == "http://a":
                raise ConnectionError("down")
            return 8

    class _W3:
        def __init__(self, prov):
            self.eth = _Eth(prov.url)

        class HTTPProvider:
            def __init__(self, url, request_kwargs=None):
                self.url = url

    monkeypatch.setattr(_web3, "Web3", _W3)
    # BR2b: клиент RBF создаёт services.web3_factory.make_w3
    import services.web3_factory as _wf
    monkeypatch.setattr(_wf, "make_w3",
                        lambda url, timeout=None, request_kwargs=None: _W3(_W3.HTTPProvider(url)))
    op = type("Op", (), {"address": "0x" + "2" * 40})()
    assert rbf._nonce_consumed(op, 7) is True
    assert tried == ["http://a", "http://b"]
