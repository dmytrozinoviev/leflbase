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
