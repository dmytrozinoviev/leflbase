"""Классификатор ответов RPC: NEG — вердикт про запрос, FAIL — про узел (уроки 16, 19, 21)."""
from chain.rpc import FAIL, NEG, classify_error, is_rate_limited


def test_request_errors_are_verdicts():
    for e in ({"code": -32000, "message": "execution reverted"}, {"code": -32000, "message": "nonce too low"},
              {"code": -32000, "message": "insufficient funds for gas"}, {"message": "already known"},
              {"code": -32603, "message": "execution reverted: ProfitTooLow"}):
        assert classify_error(e) == NEG, e


def test_node_errors_are_not_verdicts():
    for e in ({"code": 429, "message": "Too Many Requests"}, {"code": -32005, "message": "limit exceeded"},
              {"code": -32011, "message": "getLogs not available"}, {"message": "header not found"},
              {"message": "daily request count exceeded, request rate limited"},
              {"code": -32602, "message": "block range is too wide"}, {"message": "Upstream error"}):
        assert classify_error(e) == FAIL, e


def test_quota_is_rate_limit_for_everyone():
    assert is_rate_limited("HTTP 429") and is_rate_limited("Your daily quota is exhausted")
    assert not is_rate_limited("execution reverted")


def test_reserve_nodes_only_after_healthy_primary():
    """15.12: ключевые узлы в холодном пуле — запас: в круг spread не входят, идут за здоровыми основными и раньше сбойных."""
    import time
    from chain.rpc import Pool
    p = Pool(["https://a.example", "https://b.example", "https://c.example"], "read", spread=True,
             reserve=["https://k1.example", "https://k2.example", "https://a.example"])
    assert [n.host for n in p.reserve] == ["k1.example", "k2.example"]          # дубль основного — не запас
    firsts = {p.order()[0].host for _ in range(30)}
    assert firsts == {"a.example", "b.example", "c.example"}                    # круг — только основные
    for _ in range(30):
        assert [n.host for n in p.order()[-2:]] == ["k1.example", "k2.example"]
    for n in p.primary:
        n.fail_until = time.monotonic() + 60                                     # все основные в остывании
    assert [n.host for n in p.order()[:2]] == ["k1.example", "k2.example"]
