"""R8 RPC-ревизии 27.09 (хвост, найденный при съёмке карты в R7).

• oracle_tx_worker — второй 4-Гц поллер AnswerUpdated — брал w3 из общего rpc_logs_pool:
  голова Tenderly (soak 4 Гц: 429 на 18-й с), дальше выбор по score, где base.org (лимит
  общий с mainnet-preconf) выигрывает по задержке.
• rpc_logs_pool: base.org на [4], AllThatNode на [2]; rpc_cold_pool: base.org [1] при
  поиске всегда с индекса 0 — весь трафик пула в base.org.
"""

import inspect

import config


def _host(u):
    return u.split("//")[-1].split("/")[0]


def test_oracle_tx_does_not_use_the_shared_logs_pool_w3():
    import workers.oracle_tx_worker as otx
    src = inspect.getsource(otx.oracle_tx_worker) if hasattr(otx, "oracle_tx_worker") \
        else inspect.getsource(otx)
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    assert "get_logs_w3 as get_cold_w3" not in code
    assert "_so._ORACLE_LOGS_URL_POOL" in code
    # общая таблица кулдаунов и классификатор с oracle_logs_loop
    assert "_so._logs_url_cool_until" in code and "_so._logs_cooldown_for" in code
    assert "_head_retry_sec" in code        # KT (02.11): возврат к голове — через _so._head_retry_sec (с ключа 15 с)


def test_oracle_tx_getlogs_error_is_masked():
    import workers.oracle_tx_worker as otx
    src = inspect.getsource(otx)
    assert 'getLogs error: {e}' not in src
    assert 'getLogs error: {_mask_urls(e)' in src


def test_logs_pool_has_no_base_org_and_no_dead():
    import services.rpc_logs_pool as lp
    hosts = [_host(p.url) for p in lp._providers]
    assert hosts
    assert not any(h.endswith("base.org") for h in hosts)
    assert not any(h in config._DEAD_RPC_HOSTS for h in hosts)
    assert lp._providers[0].name == "publicnode"


def test_cold_pool_head_is_not_base_org_and_base_org_is_last():
    import services.rpc_cold_pool as cp
    names = [p.name for p in cp._providers]
    assert names[0] != "base.org"
    if config.RPC_NATIVE:
        assert names[-1] == "base.org"


def test_ws_lead_watchdog_candidates_put_base_org_last():
    import workers.oracle_tx_worker as otx
    otx._WSL_RPC_CANDIDATES = []
    try:
        c = otx._wsl_candidates()
        assert not _host(c[0]).endswith("base.org")
        if config.RPC_NATIVE:
            assert c[-1] == config.RPC_NATIVE
    finally:
        otx._WSL_RPC_CANDIDATES = []
