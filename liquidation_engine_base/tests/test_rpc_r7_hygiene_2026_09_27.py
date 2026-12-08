"""R7 RPC-ревизии 27.09: ключи не в лог, одна строка [RPC] на все пулы.

journald Lightsail за 48 ч: ключи утекали в [ORACLE_AIO], [ORACLE_TX], [PRICE], [UNI_WS],
[SVR_SCHED] — web3/aiohttp/requests/websockets кладут URL целиком в текст исключения.
"""

import pytest

from services.url_mask import host_of, mask_urls

KEY = "a1b2c3d4e5f6SECRET"


@pytest.mark.parametrize("text", [
    f"401, message='Unauthorized', url=URL('https://rpc.ankr.com/base/{KEY}')",          # aiohttp
    f"429 Client Error: Too Many Requests for url: https://base-mainnet.core.chainstack.com/{KEY}",  # requests
    f"Could not connect to: wss://base-mainnet.g.alchemy.com/v2/{KEY}. Retries exceeded",  # web3 WS
    f"server rejected WebSocket connection (wss://api.zan.top/node/v1/base/mainnet/{KEY})",
    f"https://base-mainnet.infura.io/v3/{KEY}",
])
def test_mask_urls_strips_the_key_keeps_the_host(text):
    out = mask_urls(text)
    assert KEY not in out
    assert "://" in out and "/…" in out


def test_host_of():
    assert host_of(f"https://base-mainnet.core.chainstack.com/{KEY}") == "base-mainnet.core.chainstack.com"
    assert host_of(f"wss://api.zan.top/node/v1/base/mainnet/{KEY}") == "api.zan.top"
    assert host_of("") == "?" and host_of(None) == "?"


def test_rpc_line_counts_errors_per_window(monkeypatch):
    import services.rpc_health as rh
    import services.rpc_protocol_pool as rpp
    rh._last_errors.clear()
    rh._last_at = 0.0
    rh.summary()                                  # база окна
    p = rpp._providers[0]
    monkeypatch.setattr(p, "total_errors", p.total_errors + 7)
    line = rh.summary()
    assert line.startswith("[RPC] ")
    assert f"protocol/{p.name}=7" in line
    assert "quarantined=" in line
    line2 = rh.summary()                          # новое окно — без новых ошибок
    assert f"protocol/{p.name}=" not in line2


def test_rpc_line_lists_all_pools():
    import services.rpc_health as rh
    line = rh.summary()
    for pool in ("cold ", "logs ", "protocol ", "oracle_logs "):
        assert pool in line, pool


def test_oracle_loop_rotation_is_counted_for_rpc_line():
    import workers.sniper_oracle as so
    import inspect
    src = inspect.getsource(so.oracle_logs_loop)
    assert "_logs_url_err_count" in src


def test_no_truncated_url_prints_left():
    """`url[:45]` / `url[:50]` / `url[:60]` — хост + часть ключа. Во всех рабочих модулях — хост."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    bad = []
    for p in list((root / "workers").glob("*.py")) + list((root / "services").glob("*.py")):
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if "print(" in line and re.search(r"\{_?[a-z_]*url[a-z_]*\[:\d+\]\}", line):
                bad.append(f"{p.name}:{i}")
    assert not bad, bad


def test_rpc_line_is_rate_limited():
    """Первый деплой 27.09: строка стояла вне heartbeat-ветки — 108 строк за 10 мин."""
    import services.rpc_health as rh
    rh._last_at = 0.0
    assert rh.maybe_summary() is not None
    assert rh.maybe_summary() is None          # сразу второй раз — нет
    assert rh.maybe_summary(min_interval=0.0) is not None


def test_rpc_line_is_inside_the_heartbeat_branch():
    import inspect
    import workers.morpho_scan_worker as msw
    src = inspect.getsource(msw)
    i = src.index("maybe_summary as _rpc_summary")
    hb = src.rfind("if time.time() - _last_stats_log >= _STATS_LOG_SEC:", 0, i)
    assert hb != -1
    indent_if = len(src[:hb].split("\n")[-1])
    line = src[:i].split("\n")[-1]
    assert len(line) - len(line.lstrip()) > indent_if, "печать обязана быть внутри heartbeat-if"
