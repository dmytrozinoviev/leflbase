"""R6 RPC-ревизии 27.09: SVR-планировщик и ratio-воркер сняты с base.org.

base.org делит лимит с mainnet-preconf. SVR держал на нём ~4 req/s фона (getLogs+blockNumber
раз в 0.5 с, getAssetPrice раз в 0.15 с в окне apply), на каждом старте — 7× `bootstrap
failed: 429`, а `_onchain_ratio_worker` был прибит к RPC_NATIVE без ротации
(`ONCHAIN_RATIO_FAIL weETH/wstETH … 429`).
"""

import inspect

import config
import workers.svr_apply_scheduler as sch


def _host(u):
    return u.split("//")[-1].split("/")[0]


def test_http_order_head_is_not_base_org_and_base_org_is_last():
    urls = sch._svr_http_urls()
    assert urls and not _host(urls[0]).endswith("base.org")
    if config.RPC_BLASTAPI:
        assert urls[0] == config.RPC_BLASTAPI
    if config.RPC_NATIVE:
        assert urls[-1] == config.RPC_NATIVE
    assert len(urls) == len(set(urls)), "RPC_WARM = Tenderly — без дубля"


def test_newheads_price_reader_is_not_pinned_to_native():
    src = inspect.getsource(sch._newheads_apply_loop)
    assert '_make_w3(\n        getattr(config, "RPC_NATIVE"' not in src
    assert "_svr_http_urls()" in src


def test_bootstrap_stops_rpc_after_first_429_but_keeps_hard_skips():
    calls = []

    class _W3:
        class eth:
            @staticmethod
            def contract(*a, **k):
                calls.append(1)
                raise RuntimeError("429 Too Many Requests")

    a2a, tok, cut, cs, hard = sch._bootstrap(_W3())
    assert len(calls) == 1, "после 429 остальные фиды на том же узле не дёргаем"
    assert {"ARB", "LINK", "WBTC"} <= hard, "конфиг-пропуски не теряются"
    assert tok == {}


def test_bootstrap_non_429_error_does_not_stop_the_attempt():
    calls = []

    class _W3:
        class eth:
            @staticmethod
            def contract(*a, **k):
                calls.append(1)
                raise RuntimeError("execution reverted")

    sch._bootstrap(_W3())
    assert len(calls) > 1


def test_main_loop_returns_to_head_and_rotates_on_4xx():
    src = inspect.getsource(sch.svr_apply_scheduler)
    assert "_HEAD_RETRY_SEC" in src and 'to=0' in src
    assert '"400"' in src


def test_ratio_worker_uses_rotating_spot_client():
    import workers.price_worker as pw
    code = "\n".join(l for l in inspect.getsource(pw._onchain_ratio_worker).splitlines()
                     if not l.strip().startswith("#"))
    assert "rpc = RPC_NATIVE" not in code
    assert "get_spot_w3" in code and "rotate=True" in code
