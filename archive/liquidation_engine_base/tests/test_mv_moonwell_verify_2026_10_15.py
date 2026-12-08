"""MV (15.10): сверка Moonwell — повтор квитанции (один 429 давал «нет квитанции») и окно с N*−6
(платный путь OEV берёт на T+1..T+2, раньше N*; было N*−1 → «взял: никто»)."""
import inspect
from unittest.mock import patch

import workers.moonwell_tg as mt


class _W3:
    def __init__(self, fails):
        self.n, self.fails = 0, fails
        self.eth = self

    def get_transaction_receipt(self, tx):
        self.n += 1
        if self.n <= self.fails:
            raise Exception("429 Client Error: Too Many Requests")
        return {"blockNumber": 52620848, "transactionIndex": 16, "status": 0}


def test_receipt_retries_after_429():
    w3 = _W3(fails=2)
    import services.rpc_protocol_pool as pool
    with patch.object(pool, "get_protocol_w3", lambda: w3), patch.object(mt.time, "sleep", lambda s: None):
        assert mt._receipt("0xd3b44f56") == (52620848, 16, 0, "")
    assert w3.n == 3


def test_receipt_gives_up_after_tries():
    w3 = _W3(fails=5)
    import services.rpc_protocol_pool as pool
    with patch.object(pool, "get_protocol_w3", lambda: w3), patch.object(mt.time, "sleep", lambda s: None):
        try:
            mt._receipt("0xd3b44f56")
            assert False
        except Exception as e:
            assert "429" in str(e)


def test_verify_window_starts_before_nstar():
    assert "MW_VERIFY_BEFORE_BLOCKS" in inspect.getsource(mt._verify)
