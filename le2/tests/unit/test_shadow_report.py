"""tools/shadow_report: разбор журнала и текст пуша (без сети)."""
import json
import time

from tools.shadow_report import health, journal_records, render


def test_health_and_render(tmp_path):
    t0 = time.time() - 100
    recs = [{"t": t0 - 50, "k": "heartbeat", "lag_ms_max": 999},
            {"t": t0 + 1, "k": "heartbeat", "lag_ms_max": 40, "book_errors": 2,
             "morpho": {"markets": 5, "positions": 10, "drift": 0}, "feed": {"gap": 0, "reconcile_fail": 1},
             "rpc": {"a.io|read|eth_call|ok": 10, "a.io|read|eth_call|rate": 3, "b.io|hot|eth_getLogs|fail": 1}},
            {"t": t0 + 2, "k": "book_gap"}, {"t": t0 + 3, "k": "vt_place"},
            {"t": t0 + 4, "k": "loop_lag", "ms": 760, "where": "chain/codec.py:28 enc ×4 < types:is_bytes | main.py:240 books_loop"},
            {"t": t0 + 5, "k": "loop_lag", "ms": 230, "where": "chain/codec.py:28 enc ×2 < address:is_hex"}]
    (tmp_path / "journal-2026-12-15.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\nбитая строка\n")
    got = journal_records(tmp_path, t0)
    assert len(got) == 5
    h = health(got)
    assert h["lag_ms_max"] == 40 and h["alerts"] == {"book_gap": 1} and h["rate429"] == 3
    assert h["rpc"]["a.io"] == {"ok": 10, "rate": 3}
    txt = render(t0, {"morpho": {"n": 4, "in_book": 4, "in_targets": 3, "atlas": 2, "bonus_usd": 100}}, "—", h,
                 {"state": "active", "restarts": "0", "cpu_pct": 12.5, "up_h": 24.0, "mem_mb": 300})
    assert "в книге 4 (100%)" in txt and "CPU 12.5%" in txt and "Что сделать" in txt
    assert h["loop_lag"] == [230, 760] and "замеров > 200 мс 2 (p50 230, max 760)" in txt
    assert "где цикл стоял" in txt and "6: chain/codec.py:28 enc; 1: main.py:240 books_loop" in txt
