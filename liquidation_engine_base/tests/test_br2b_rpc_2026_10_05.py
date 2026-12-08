"""BR2b (2026-10-05, BR0 §5.1/§5.4b/§5.9): RPC-код — карантин из .env, web3 без повторов, балансы операторов
через пул с частичным успехом, маскировка секретов в журнале."""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import config

ROOT = Path(__file__).resolve().parents[1]
CS = "base-mainnet.core.chainstack.com"


# ── 1. RPC_QUARANTINE_HOSTS ─────────────────────────────────────────────────────────────
def _config_in_subprocess(extra_env: dict) -> dict:
    env = dict(os.environ)
    env.update({"RPC_CHAINSTACK": f"https://{CS}/k", "WSS_CHAINSTACK": f"wss://{CS}/k",
                "RPC_BLASTAPI": "https://base-mainnet.public.blastapi.io"})
    env.update(extra_env)
    code = ("import json, config; print(json.dumps({'rpc': config.RPC_CHAINSTACK, 'wss': config.WSS_CHAINSTACK, "
            "'dead': config._is_dead_rpc('https://%s/x'), 'fb': list(config.RPC_FLASHBLOCKS_FEED_FALLBACKS), "
            "'blast': config.RPC_BLASTAPI}))" % CS)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_quarantine_env_default_keeps_chainstack():
    r = _config_in_subprocess({"RPC_QUARANTINE_HOSTS": ""})
    assert r["rpc"] == f"https://{CS}/k" and r["wss"] == f"wss://{CS}/k"
    assert r["dead"] is False


def test_quarantine_env_drops_chainstack_everywhere():
    r = _config_in_subprocess({"RPC_QUARANTINE_HOSTS": f" {CS.upper()} ,shared.us-east-1.getblock.io"})
    assert r["rpc"] == "" and r["wss"] == ""
    assert r["dead"] is True
    # фолбэки preconf-фида по умолчанию (Chainstack, blastapi, Tenderly — RL2 15.10) — Chainstack уходит
    assert r["fb"] == [r["blast"], "https://base.gateway.tenderly.co"]


# ── 2. web3_factory ─────────────────────────────────────────────────────────────────────
class _H429(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):
        _H429.hits += 1
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(429)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def srv429():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H429)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    _H429.hits = 0
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


@pytest.mark.parametrize("flag", [False, True])
def test_factory_retry_config_follows_flag(monkeypatch, flag):
    from services import web3_factory as wf
    monkeypatch.setattr(config, "WEB3_NO_RETRY", flag)
    w3 = wf.make_w3("http://127.0.0.1:1", timeout=0.25, request_kwargs={"headers": {"User-Agent": "x"}})
    rc = w3.provider.exception_retry_configuration
    assert (rc is None) == flag
    assert w3.provider._request_kwargs == {"headers": {"User-Agent": "x"}, "timeout": 0.25}
    aw3 = wf.make_async_w3("http://127.0.0.1:1")
    assert (aw3.provider.exception_retry_configuration is None) == flag


def test_429_fails_fast_with_flag_and_retries_without(monkeypatch, srv429):
    """Тот самый класс: eth_call на узле в 429. Без флага — 5 запросов и ≥ 1.9 с; с флагом — 1 и сразу."""
    from services import web3_factory as wf
    res = {}
    for flag in (False, True):
        monkeypatch.setattr(config, "WEB3_NO_RETRY", flag)
        _H429.hits = 0
        w3 = wf.make_w3(srv429, timeout=1.0)
        t0 = time.monotonic()
        with pytest.raises(Exception):
            w3.eth.call({"to": "0x" + "1" * 40, "data": "0x"})
        res[flag] = (_H429.hits, time.monotonic() - t0)
    assert res[False][0] == 5 and res[False][1] >= 1.8
    assert res[True][0] == 1 and res[True][1] < 0.5


@pytest.mark.parametrize("flag", [False, True])
def test_web3_retry_line_printed_in_both_states(monkeypatch, capsys, flag):
    from services import web3_factory as wf
    monkeypatch.setattr(config, "WEB3_NO_RETRY", flag)
    wf.reset()
    wf._note("a.example", 5.0, True)
    wf._note("b.example", 1900.0, False)
    wf._st["since"] -= 61
    wf._note("a.example", 1200.0, True)
    out = capsys.readouterr().out
    assert "[WEB3_RETRY]" in out and "calls=3 err=1 by_host=b.example:1" in out and "ok_slow=1" in out
    assert f"flag={'on' if flag else 'off'}" in out
    wf.reset()


def test_confirm_chain_built_by_factory(monkeypatch):
    import workers.morpho_gate as mg
    monkeypatch.setattr(config, "WEB3_NO_RETRY", True)
    monkeypatch.setattr(mg, "_confirm_fetchers", [])
    chain = mg._get_confirm_fetchers()
    assert chain
    for _name, fetcher, _tag in chain:
        assert fetcher.w3.provider.exception_retry_configuration is None
    monkeypatch.setattr(mg, "_confirm_fetchers", [])


# ── 3. балансы операторов ───────────────────────────────────────────────────────────────
def test_operator_balances_partial_success(monkeypatch):
    import services.web3_factory as wf
    import workers.sniper_loop as sl

    class _Eth:
        def __init__(self, url):
            self.url = url

        def get_balance(self, addr):
            if self.url == "http://dead" or addr == "0xBAD":
                raise ConnectionError("403 Forbidden for url: http://dead/SECRET")
            return 10 ** 16

    class _W3:
        def __init__(self, url):
            self.eth = _Eth(url)

    monkeypatch.setattr(wf, "make_w3", lambda url, timeout=None, request_kwargs=None: _W3(url))
    monkeypatch.setattr(sl, "_op_bal_w3", {})
    got, failed = sl._read_operator_balances(["0xA", "0xBAD", "0xC"], ["http://dead", "http://live"])
    assert got == {"0xA": 10 ** 16, "0xC": 10 ** 16}
    assert failed == {"0xBAD": ["dead", "live"]}


def test_operator_balance_urls_skip_quarantine_and_dups(monkeypatch):
    import workers.sniper_loop as sl
    monkeypatch.setattr(config, "OPERATORS_BALANCE_URLS",
                        f"https://{CS}/k, https://base-rpc.publicnode.com,https://base-rpc.publicnode.com,wss://x")
    monkeypatch.setitem(config._DEAD_RPC_HOSTS, CS, "test")
    assert sl._operator_balance_urls() == ["https://base-rpc.publicnode.com"]
    monkeypatch.setattr(config, "OPERATORS_BALANCE_URLS", "")
    d = sl._operator_balance_urls()
    assert d and all(u.startswith("http") for u in d) and len(d) == len(set(d))


def test_flags_default_off():
    src = (ROOT / "config.py").read_text()
    assert 'os.getenv("WEB3_NO_RETRY", "0")' in src
    assert 'os.getenv("OPERATORS_BALANCE_POOL", "0")' in src
    assert 'os.getenv("RPC_QUARANTINE_HOSTS", "")' in src


# ── 4. маскировка (F10) ─────────────────────────────────────────────────────────────────
def test_mask_dsn_and_ws_error():
    from services.url_mask import mask_dsn, mask_urls
    assert mask_dsn("postgresql://radar_base:s3cr3t@localhost:5432/db") == \
        "postgresql://radar_base:***@localhost:5432/db"
    assert mask_dsn("postgresql://localhost/db") == "postgresql://localhost/db"
    e = f"Could not connect to: wss://{CS}/abcdef0123456789. Retries exceeded max of 5."
    assert "abcdef" not in mask_urls(e) and CS in mask_urls(e)


def test_log_sites_masked():
    assert "mask_dsn(DATABASE_URL)" in (ROOT / "db/database.py").read_text()
    assert "_mask_uni(e)" in (ROOT / "workers/uniswap_ws_worker.py").read_text()
    assert "_mask_ob(_ob_err)" in (ROOT / "workers/sniper_loop.py").read_text()
