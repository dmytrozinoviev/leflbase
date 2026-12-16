"""Стенд реплея пролива (research/replay_0306): разбор данных сбора без сети — победители, раунд по логам оракулов,
цели рынка, сводка. Исполнение на anvil — только на сервере."""
import json

from oracle.aggregators import T_ANSWER_UPDATED, T_SECONDARY
from research.replay_0306 import replay as R

AGG, MID = "0x" + "ab" * 20, "0x" + "11" * 32
B1, B2 = "0x" + "0a" * 20, "0x" + "0b" * 20


def w32(x):
    return f"{x:064x}"


def liq(borrower, seized=10 ** 8, mid=MID):
    return ["0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
            [R.T_MORPHO_LIQ, mid, "0x" + "00" * 32, "0x" + "00" * 12 + borrower[2:]],
            "0x" + w32(50_000 * 10 ** 6) + w32(1) + w32(seized) + w32(0) + w32(0)]


def test_load_winners_round_and_summary(tmp_path):
    rc = {"0xw1": {"status": 1, "to": "0xbot", "blk": 1003, "idx": 7, "egp": 200 * 10 ** 9, "gas": 900_000,
                   "logs": [liq(B1)]},
          "0xw2": {"status": 1, "to": "0xbot", "blk": 1100, "idx": 2, "egp": 10 ** 9, "gas": 1, "logs": [liq(B2), liq(B1)]},
          "0xat": {"status": 1, "to": R.ATLAS, "blk": 1000, "idx": 3, "egp": 1, "gas": 1, "logs": [liq(B2)]}}
    (tmp_path / "receipts.jsonl").write_text("\n".join(json.dumps([h, v]) for h, v in rc.items()) + "\n{оборвано")
    logs = [[AGG, [T_ANSWER_UPDATED, "0x" + w32(58_000 * 10 ** 8), "0x" + w32(700)], "0x" + w32(1), 998, 1, "0xtt"],
            [AGG, [T_SECONDARY, "0x" + w32(700)], "0x", 1000, 3, "0xat"],
            [AGG, [T_SECONDARY, "0x" + w32(701)], "0x", 1004, 3, "0xlater"]]
    (tmp_path / "oracle.jsonl").write_text(json.dumps([900, 1999, logs]) + "\n")
    inp = {"txs": [["0xat", 0], ["0xw1", 1], ["0xw2", 1]]}
    (tmp_path / "inputs.json").write_text(json.dumps(inp))
    rc2, lg, inp2 = R.load_data(tmp_path)
    assert set(rc2) == set(rc) and len(lg) == 3
    ws = R.winners(rc2, inp2, 10)
    assert [w["tx"] for w in ws] == ["0xw1"]                       # Atlas и пачка из двух ликвидаций — не одиночки
    assert (ws[0]["borrower"], ws[0]["seized"], ws[0]["id"]) == (B1, 10 ** 8, MID)
    assert sorted(R.market_liqs(rc2)[MID]) == [(1000, B2), (1003, B1), (1100, B1), (1100, B2)]
    rd = R.round_of(lg, {AGG}, 1003, 7)                            # разлок 701 в 1004 — позже победителя
    assert (rd["round"], rd["b0"], rd["i0"], rd["bt"], rd["answer"], rd["mc"]) == (700, 1000, 3, 998, 58_000 * 10 ** 8, "0xat")
    assert R.round_of(lg, {AGG}, 1000, 2) is None                  # до metacall разлока нет
    assert R.round_of(lg, {AGG}, 1000 + 151, 0) is None            # последний разлок 701, а его transmit в логах нет
    assert R.round_of(lg[:2], {AGG}, 1000 + 150, 0)["round"] == 700 and R.round_of(lg[:2], {AGG}, 1000 + 151, 0) is None
    rows = [{"klass_w": "tail", "klass": "b0", "at": "end·+1", "ahead": True, "net_eth": 0.5},
            {"klass_w": "tail", "klass": "tail", "at": "bw·pre", "ahead": False, "net_eth": -0.01},
            {"klass_w": "b0", "at": None, "ahead": False, "late": True}, {"tx": "x", "skip": "ошибка"}]
    s = R.summary(rows)
    assert s["skipped"] == {"ошибка": 1} and s["by_class"]["b0"]["late"] == 1
    t = s["by_class"]["tail"]
    assert (t["n"], t["ahead"], t["true_and_loss"], t["net_eth"], t["planned_b0"]) == (2, 1, 1, 0.5, 1)
    rows2 = [{"klass_w": "b0", "at": "b0·mc", "ahead": False, "net_eth": 0.3, "limit_ok": False, "balance_ok": False},
             {"klass_w": "b0", "at": "b0·mc", "ahead": True, "net_eth": 0.2, "limit_ok": True, "balance_ok": True}]
    b = R.summary(rows2)["by_class"]["b0"]
    assert (b["ahead"], b["net_eth"], b["limit_short"], b["balance_short"]) == (1, 0.2, 1, 1)  # за победителем — не в нетто
