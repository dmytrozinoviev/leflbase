"""MRB (18.11): перепись Morpho из morpho_refresh — одной транзакцией; счётчик census — одним COUNT."""
from contextlib import contextmanager

from db import database as dbm
from workers import morpho_scan_worker as feeder


def test_write_census_bulk_once(monkeypatch):
    calls, per_row = [], []
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk", lambda rows, p: calls.append((list(rows), p)))
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrower", lambda *a, **k: per_row.append(a))
    rows = [("0xa", 0.9, 100.0, 120.0, 1), ("0xb", 1.5, 10.0, 30.0, 0)]
    feeder._write_census(rows)
    assert calls == [(rows, "morpho")] and per_row == []


def test_write_census_falls_back_per_row(monkeypatch):
    per_row = []
    def boom(rows, p):
        raise RuntimeError("db down")
    def one(addr, proto, hf, debt_usd, coll_usd, is_liquidatable):
        if addr == "0xbad":
            raise ValueError("bad row")
        per_row.append((addr, proto, hf, debt_usd, coll_usd, is_liquidatable))
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk", boom)
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrower", one)
    feeder._write_census([("0xa", 0.9, 1.0, 2.0, 1), ("0xbad", 1.0, 1.0, 1.0, 0), ("0xc", 2.0, 3.0, 4.0, 0)])
    assert per_row == [("0xa", "morpho", 0.9, 1.0, 2.0, 1), ("0xc", "morpho", 2.0, 3.0, 4.0, 0)]


def test_write_census_empty_noop(monkeypatch):
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk",
                        lambda rows, p: (_ for _ in ()).throw(AssertionError("called")))
    feeder._write_census([])


def test_bulk_sql_rows_match_single_upsert(monkeypatch):
    """Строки пачки = параметры старого upsert_protocol_borrower; дубли адреса — последний выигрывает."""
    captured = {}

    class Cur:
        def close(self):
            pass

    class Raw:
        def cursor(self):
            return Cur()

    @contextmanager
    def conn():
        class C:
            _raw = Raw()
        yield C()

    def ev(cur, sql, rows, page_size=100):
        captured["sql"], captured["rows"] = sql, rows

    monkeypatch.setattr(dbm, "get_connection", conn)
    monkeypatch.setattr(dbm, "_now", lambda: "NOW")
    monkeypatch.setattr(dbm.psycopg2.extras, "execute_values", ev)
    a = "0x" + "11" * 20
    b = "0x" + "22" * 20
    n = dbm.upsert_protocol_borrowers_hf_bulk(
        [(a, 0.9, 100.0, 120.0, 1), (b, 0.0, 0.0, 0.0, 0), (a, 0.8, 101.0, 119.0, 1)], "morpho")
    assert n == 2
    rows = {r[0].lower(): r for r in captured["rows"]}
    ra, rb = rows[a], rows[b]
    assert ra[1:9] == ("morpho", "NOW", "NOW", 0.8, 1, 101.0, 119.0, 1) and ra[9] > 0      # последний; hf>0 → ts
    assert rb[4] == 0.0 and rb[9] == 0.0                                                   # hf=0 → ts 0 (как было)
    assert "ON CONFLICT(address, protocol) DO UPDATE" in captured["sql"] and "VALUES %s" in captured["sql"]
