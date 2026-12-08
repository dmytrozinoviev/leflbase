"""MW-DN (07.11): после Denim блок 0.2 с — скан/отчёт считают окно и блоки по времени цепи, не по 2 с/блок."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import base_market_watch as P  # noqa: E402
import base_market_watch_report as R  # noqa: E402

FB, FT = 53_556_127, 1_793_901_600     # первый блок Denim и его время


def test_bn_to_ts_piecewise():
    assert P.bn_to_ts(FB, FB, FT) == FT
    assert P.bn_to_ts(FB + 10, FB, FT) == FT + 2      # после — 0.2 с
    assert P.bn_to_ts(FB - 10, FB, FT) == FT - 20     # до — 2 с


def test_block_at_binary_search():
    class Fake:
        def __call__(self, m, p):
            bn = int(p[0], 16)
            return {"timestamp": hex(int(P.bn_to_ts(bn, FB, FT)))}
    rpc = Fake()
    # 7 суток до головы через 1 сутки после Denim: 1 сут Denim + 6 сут по 2 с
    head = FB + 432_000
    head_ts = int(P.bn_to_ts(head, FB, FT))
    start = P.block_at(rpc, head_ts - 7 * 86400, head - int(7 * 86400 / 0.2), head)
    assert start == FB - 6 * 43_200


def test_report_deploy_block_and_days_with_fork_meta():
    meta = {"head": FB + 432_000, "head_ts": FT + 86_400, "fork_bn": FB, "fork_ts": FT}
    assert R.deploy_block(meta, FT + 3600) == FB + 18_000
    assert R.deploy_block(meta, FT - 3600) == FB - 1_800
    assert R.days_back({"bn": 0, "ts": FT + 86_400 - 100}, meta) == 0
    assert R.days_back({"bn": 0, "ts": FT - 1}, meta) == 1


def test_report_old_meta_falls_back_to_2s():
    meta = {"head": 1_000_000, "ts": "2026-10-26 06:00 UTC"}
    assert R.days_back({"bn": 1_000_000 - 43_200}, meta) == 1
