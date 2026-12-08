"""R3 RPC-ревизии 27.09: карантин мёртвых провайдеров по хосту (config._DEAD_RPC_HOSTS).

У ключевых URL ключ в пути — точное совпадение по URL (_DEAD_RPC_URLS, как у Lava) их не
ловит, а значения приезжают из серверного `.env`. 10 провайдеров с 0/10 на пачке сидели
в cold/protocol/logs-пулах, в sniper_oracle, breakdown-пуле, broadcast-тире и confirm-цепочке.
"""

import importlib

import pytest

import config


def _host(u: str) -> str:
    return u.split("//")[-1].split("/")[0].split(":")[0].lower()


def _strings(v, depth=0):
    if depth > 3:
        return
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in list(v.keys()) + list(v.values()):
            yield from _strings(x, depth + 1)
    elif isinstance(v, (list, tuple, set, frozenset)):
        for x in v:
            yield from _strings(x, depth + 1)


class TestHostQuarantine:
    def test_keyed_url_on_dead_host_reads_empty(self, monkeypatch):
        monkeypatch.setenv("RPC_R3_PROBE", "https://rpc.ankr.com/base/deadbeefkey")
        assert config._rpc_env("RPC_R3_PROBE") == ""

    def test_dead_env_value_falls_back_to_live_default(self, monkeypatch):
        monkeypatch.setenv("RPC_R3_PROBE", "https://base.blockpi.network/v1/rpc/KEY")
        assert config._rpc_env("RPC_R3_PROBE", "https://base-rpc.publicnode.com") \
            == "https://base-rpc.publicnode.com"

    def test_live_hosts_pass(self):
        for u in ("https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co",
                  "https://base-mainnet.core.chainstack.com/abc", "https://mainnet.base.org"):
            assert not config._is_dead_rpc(u), u

    def test_every_quarantine_line_is_dated(self):
        for host, why in config._DEAD_RPC_HOSTS.items():
            assert "2026-" in why, host

    def test_all_ten_from_the_revision_are_in(self):
        for h in ("rpc.ankr.com", "8453.rpc.thirdweb.com", "base.rpc.thirdweb.com",
                  "base.blockpi.network", "base-mainnet.gateway.tatum.io",
                  "api-base-mainnet-archive.n.dwellir.com", "base-rpc.blockreq.com",
                  "base-mainnet.g.allthatnode.com", "open-platform.nodereal.io", "1rpc.io"):
            assert h in config._DEAD_RPC_HOSTS, h

    def test_startup_line_carries_no_key(self, monkeypatch):
        """Прежний print печатал `{key}={raw}` — полный URL с ключом в journald."""
        before = len(config._QUARANTINED)
        monkeypatch.setenv("RPC_R3_PROBE", "https://rpc.ankr.com/base/SECRETKEY123")
        config._rpc_env("RPC_R3_PROBE")
        added = config._QUARANTINED[before:]
        del config._QUARANTINED[before:]
        assert added and "SECRETKEY123" not in added[0] and "rpc.ankr.com" in added[0]

    def test_config_rpc_vars_have_no_dead_hosts(self):
        for name in dir(config):
            if name.startswith(("RPC_", "WSS_", "WS_")):
                for s in _strings(getattr(config, name)):
                    if "://" in s:
                        assert _host(s) not in config._DEAD_RPC_HOSTS, (name, _host(s))


# Модули, где мёртвые сидели по ревизии §R3; проверяем все их модульные списки URL.
_POOL_MODULES = (
    "services.rpc_cold_pool",
    "services.rpc_protocol_pool",
    "services.rpc_logs_pool",
    "services.receipt_collector",
    "workers.position_breakdown_worker",
    "workers.sniper_broadcast",
    "workers.sniper_oracle",
    "services.flashblocks_feed",
)


@pytest.mark.parametrize("modname", _POOL_MODULES)
def test_pool_modules_have_no_quarantined_hosts(modname):
    mod = importlib.import_module(modname)
    for attr in dir(mod):
        if attr.startswith("__"):
            continue
        for s in _strings(getattr(mod, attr, None)):
            if s.startswith("http"):
                assert _host(s) not in config._DEAD_RPC_HOSTS, (modname, attr, _host(s))


def test_confirm_chain_has_no_quarantined_hosts():
    import workers.morpho_gate as mg
    mg._confirm_fetchers = []
    try:
        chain = mg._get_confirm_fetchers()
        for name, f, _tag in chain:
            url = f.w3.provider.endpoint_uri
            assert _host(url) not in config._DEAD_RPC_HOSTS, (name, _host(url))
    finally:
        mg._confirm_fetchers = []


def test_confirm_override_drops_dead_hosts():
    import workers.morpho_gate as mg
    out = mg._parse_confirm_override(
        "a=https://rpc.ankr.com/base/K,b=https://base-rpc.publicnode.com")
    assert [n for n, _ in out] == ["b"]


def test_receipt_env_list_drops_dead_hosts(monkeypatch):
    import services.receipt_collector as rc
    monkeypatch.setattr(config, "RPC_RECEIPT_URLS",
                        "https://base.blockpi.network/v1/rpc/K,https://base-rpc.publicnode.com")
    monkeypatch.setattr(rc, "_receipt_urls_cache", None)
    try:
        assert rc._receipt_urls() == ["https://base-rpc.publicnode.com"]
    finally:
        rc._receipt_urls_cache = None
