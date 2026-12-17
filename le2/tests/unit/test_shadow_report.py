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


def test_m1_match_plan_before_liq_ahead_and_windows():
    """Сессия 6 ч.1: план M1 к ликвидации — тот же (рынок, заёмщик), поставлен не позже её блока и ещё жив по окну
    режима; «впереди» — только вне Atlas и при ставке выше победителя."""
    from tools.shadow_report import m1_lines, m1_match
    MK, A, B, C = "0x" + "11" * 32, "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20
    D = "0x" + "d0" * 20
    plans = [{"k": "m1_plan", "market": MK, "borrower": A, "mode": "transmit", "klass": "tail", "block0": 100,
              "head": 100, "tip_gwei": 200.0, "x": 0.05, "edge_eth": 0.01},
             {"k": "m1_plan", "market": MK, "borrower": B, "mode": "transmit", "klass": "b0", "block0": 100, "head": 100,
              "tip_gwei": 900.0, "x": 0.07, "edge_eth": 0.02},
             {"k": "m1_plan", "market": MK, "borrower": C, "mode": "advance", "klass": "b0", "block0": 10, "head": 10,
              "tip_gwei": 50.0, "x": 0.03, "edge_eth": 0.0}]
    liqs = [{"proto": "morpho", "market": MK, "borrower": A, "block": 140, "tip_gwei": 180.0, "atlas": 0, "agg": D,
             "bonus_usd": 500.0, "klass": "tail"},                                    # план жив, ставка выше — впереди
            {"proto": "morpho", "market": MK, "borrower": B, "block": 101, "tip_gwei": 0.0, "atlas": 1, "agg": D,
             "bonus_usd": 900.0, "klass": "b0"},                                      # Atlas — не «впереди»
            {"proto": "morpho", "market": MK, "borrower": A, "block": 99, "tip_gwei": 1.0, "atlas": 0, "agg": D,
             "bonus_usd": 10.0, "klass": "b0"},                                       # до плана — плана нет
            {"proto": "morpho", "market": MK, "borrower": C, "block": 1600, "tip_gwei": 1.0, "atlas": 0, "agg": "0xee",
             "bonus_usd": 5.0, "klass": "tail"},                                      # заранее: 10 + 1500 < 1600
            {"proto": "moonwell", "market": MK, "borrower": A, "block": 140, "agg": D}]
    m = m1_match(plans, liqs, {D}, 150, 1500)
    assert (m["liqs"], m["dual"], m["with_plan"], m["ahead"], m["bonus_plan"]) == (4, 3, 2, 1, 1400)
    txt = "\n".join(m1_lines(plans + [{"k": "m1_error"}], m))
    assert "планов 3" in txt and "ошибок 1" in txt and "✅ впереди" in txt and "плана не было" in txt and "не Dual" in txt


def test_engine_lines_and_extra_before_rounds():
    """17.12: здоровье движка в отчёте тени (цикл, поток, 429, пулы, книга, расчёты M1 и обрезки бюджета); строки M1 и
    движка стоят до раундов — обрезка под TG режет раунды, а не их."""
    from tools.shadow_report import engine_lines, health, render
    recs = [{"k": "heartbeat", "t": 1.0, "lag_ms_max": 120, "feed": {"gap": 0, "http_heads": 2},
             "rpc": {"node|logs|getLogs|rate": 3, "node|read|call|ok": 10},
             "morpho": {"markets": 76, "positions": 58022, "drift": 0},
             "pools": {"tracked": 116, "live": 110, "stream_ok": True},
             "m1": {"why": {"условия ворот": 5, "кусок 0": 1}}},
            {"k": "m1_eval", "ms": 30.0}, {"k": "m1_eval", "ms": 140.0, "cut": "планы"},
            {"k": "loop_lag", "ms": 240, "where": "chain/rpc.py:135 call ×1 < ssl:write"}, {"k": "pool_drift"}]
    txt = "\n".join(engine_lines(recs, {"state": "active", "restarts": "0", "cpu_pct": 3.0, "mem_mb": 180}))
    for s in ("рестартов 0", "429 всего 3", "рынков 76", "живых 110 из 116", "pool_drift 1", "max 140.0 мс",
              "обрезок бюджета 1", "условия ворот 5", "chain/rpc.py:135"):
        assert s in txt, s
    out = render(0.0, {}, "R" * 5000, health([]), {}, ["M1 тень: x", "движок: y"])
    assert "M1 тень: x" in out[:4000] and "движок: y" in out[:4000] and out.index("движок: y") < out.index("раунды")
