"""RL (15.10): 429 узла флешблоков — короткая пауза (0.5 с), прочие ошибки — 5 с; строка poll 60s."""
import time

import config
import services.flashblocks_feed as fb


def test_429_short_cooldown_other_long(monkeypatch):
    monkeypatch.setattr(config, "FLASHBLOCKS_429_COOLDOWN_SEC", 0.5, raising=False)
    fb._ep_note("https://a", False, Exception("429 Client Error: Too Many Requests"))
    fb._ep_note("https://b", False, Exception("ConnectionError: reset"))
    now = time.time()
    assert fb._ep_cooldown["https://a"] - now <= 0.51
    assert fb._ep_cooldown["https://b"] - now >= fb._ENDPOINT_COOLDOWN - 0.1
    assert fb.get_endpoint_stats()["https://a"]["err429"] >= 1
    fb._ep_note("https://a", True)
    assert "https://a" not in fb._ep_cooldown


def test_rpc_chain_passes_error_kind(monkeypatch):
    calls = []
    monkeypatch.setattr(fb, "_preconf_urls", lambda: ["https://p", "https://f"])
    monkeypatch.setattr(fb, "_ep_available", lambda u, now: True)

    def _at(session, url, method, params):
        raise Exception("429 Client Error: Too Many Requests")
    monkeypatch.setattr(fb, "_rpc_at", _at)
    monkeypatch.setattr(fb, "_ep_note", lambda url, ok, err=None: calls.append((url, ok, fb._is_429(err))))
    try:
        fb._rpc(None, "eth_getLogs", [])
    except Exception:
        pass
    assert calls == [("https://p", False, True), ("https://f", False, True)]


def test_rl_report_prints(capsys):
    fb._rl_report()
    assert "[FLASHBLOCKS] poll 60s:" in capsys.readouterr().out


def test_method_level_block_skips_endpoint_for_that_method_only(monkeypatch, capsys):
    fb._m_fail.clear(); fb._m_block.clear()
    monkeypatch.setattr(fb, "_preconf_urls", lambda: ["https://pre", "https://blast"])
    monkeypatch.setattr(fb, "_ep_available", lambda u, now: True)
    monkeypatch.setattr(fb, "_ep_note", lambda *a, **k: None)
    hits = []

    def _at(session, url, method, params):
        hits.append((url, method))
        if url == "https://pre" and method == "eth_getLogs":
            raise Exception("429 Client Error: Too Many Requests (-32011 request limit reached)")
        return []
    monkeypatch.setattr(fb, "_rpc_at", _at)
    for _ in range(3):
        fb._rpc(None, "eth_getLogs", [])
    assert "не отдаёт eth_getLogs" in capsys.readouterr().out
    hits.clear()
    fb._rpc(None, "eth_getLogs", [])
    assert hits == [("https://blast", "eth_getLogs")]              # заблокированный метод обходит узел
    hits.clear()
    fb._rpc(None, "eth_getBlockByNumber", [])
    assert hits == [("https://pre", "eth_getBlockByNumber")]       # другие методы — как было
    fb._m_fail.clear(); fb._m_block.clear()
