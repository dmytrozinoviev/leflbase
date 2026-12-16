"""(а) ревью Lite V3 16.12: риск «цена исполнения выше цены размера > SHOT_SAFETY (0.2%)» — только от множителей цены
оракула, которые предикаты M1 не держат (фид Dual рынка пиннится раундом и порогом answer).

Рынки — Morpho Liquidate в квитанциях пролива (сессия 2). Для каждого: оракул MorphoChainlinkOracleV2 → фиды и вольты;
для фида — вид агрегатора (typeAndVersion) и раунды за окно пролива (getRoundData вниз от последнего, без getLogs).
Шаг множителя в сторону роста цены залога (база: +, котировка: −) > порога — «опасное» обновление. Деньги рынка — сумма
repaidAssets по токену займа. Запуск на сервере: python oracle_mult.py <receipts.jsonl> <inputs.json> > out.txt
Только чтение, бесключевые узлы, ≥ 0.4 с между вызовами.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from collections import defaultdict

from eth_utils import keccak

RPCS = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-rpc.publicnode.com"]
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
LIQ = "0x" + keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
SAFETY = 0.002
WINDOWS = {"transmit 150 бл. (30 с)": 30, "заранее 1500 бл. (5 мин)": 300}
_n = 0


def sel(sig: str) -> str:
    return "0x" + keccak(text=sig)[:4].hex()


def rpc(method: str, params: list):
    global _n
    for k in range(12):
        url = RPCS[(_n + k) % len(RPCS)]
        _n += 1
        try:
            time.sleep(0.4)
            req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                          "params": params}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "research"})
            r = json.load(urllib.request.urlopen(req, timeout=20))
            if "error" in r:
                if "revert" in json.dumps(r["error"]).lower() or r["error"].get("code") == 3:
                    return None
                raise RuntimeError(r["error"])
            return r["result"]
        except Exception as e:                                    # узел — не вердикт: следующий по кругу
            err = e
            time.sleep(min(30, 2 ** k))
    raise RuntimeError(f"{method}: {err}")


def call(to: str, data: str, block: str = "latest") -> str | None:
    r = rpc("eth_call", [{"to": to, "data": data}, block])
    return None if r in (None, "0x") else r


def addr(word: str | None) -> str | None:
    if not word or len(word) < 66:
        return None
    a = "0x" + word[-40:]
    return None if int(a, 16) == 0 else a


def text(r: str | None) -> str:
    if not r or len(r) < 130:
        return "?"
    b = bytes.fromhex(r[2:])
    n = int.from_bytes(b[32:64], "big")
    return b[64:64 + n].decode(errors="replace")


def rnd(agg: str, r_id: int) -> tuple[int, int] | None:
    """(updatedAt, answer) раунда агрегатора; None — раунда нет."""
    d = call(agg, sel("getRoundData(uint80)") + hex(r_id)[2:].rjust(64, "0"))
    if not d or len(d) < 258:
        return None
    ans = int(d[66:130], 16)
    ans -= (1 << 256) if ans >> 255 else 0
    upd = int(d[194:258], 16)
    return (upd, ans) if upd else None


def main() -> None:
    rec_path, inp_path = sys.argv[1], sys.argv[2]
    inp = json.load(open(inp_path))
    lo, hi = inp["lo"], inp["hi"]
    ts_lo = int(rpc("eth_getBlockByNumber", [hex(lo), False])["timestamp"], 16)
    ts_hi = int(rpc("eth_getBlockByNumber", [hex(hi), False])["timestamp"], 16)
    money: dict[str, list] = defaultdict(lambda: [0, 0])          # id → [число, repaidAssets]
    for line in open(rec_path):
        _h, r = json.loads(line)
        for a, topics, data in r.get("logs", []):
            if a.lower() == MORPHO and topics and topics[0] == LIQ:
                m = money[topics[1]]
                m[0] += 1
                m[1] += int(data[2:66], 16)
    print(f"окно {lo}..{hi}, {(ts_hi - ts_lo) / 3600:.1f} ч, рынков с ликвидациями {len(money)}", flush=True)
    feeds: dict[str, dict] = {}
    rows = []
    for mid, (n, repaid) in sorted(money.items(), key=lambda kv: -kv[1][0]):
        p = call(MORPHO, sel("idToMarketParams(bytes32)") + mid[2:])
        if not p:
            continue
        w = [p[2 + 64 * i: 2 + 64 * (i + 1)] for i in range(5)]
        loan, coll, oracle = ("0x" + x[-40:] for x in w[:3])
        lsym = text(call(loan, sel("symbol()")))
        csym = text(call(coll, sel("symbol()")))
        parts = {}
        for g, e in (("BASE_FEED_1()", 1), ("BASE_FEED_2()", 1), ("QUOTE_FEED_1()", -1), ("QUOTE_FEED_2()", -1),
                     ("BASE_VAULT()", 1), ("QUOTE_VAULT()", -1)):
            a = addr(call(oracle, sel(g)))
            if a:
                parts[g[:-2]] = (a, e)
        rows.append((mid, csym, lsym, n, repaid, oracle, parts))
        for g, (a, _e) in parts.items():
            if "FEED" in g and a not in feeds:
                agg = addr(call(a, sel("aggregator()")))
                tv = text(call(agg, sel("typeAndVersion()"))) if agg else "?"
                feeds[a] = {"agg": agg, "kind": "dual" if tv.startswith("DualAggregator") else tv,
                            "desc": text(call(a, sel("description()")))}
    # раунды не-Dual фидов за окно: getRoundData агрегатора вниз от последнего
    for a, f in feeds.items():
        if f["kind"] == "dual" or not f["agg"]:
            continue
        last = call(f["agg"], sel("latestRound()"))
        top = int(last, 16) if last else 0
        # 16.12: раунды до конца пролива ищем двоичным поиском (раньше шли вниз от сегодняшнего и упирались в предел
        # 5000 раундов, не дойдя до окна, — частые фиды показали бы «0 опасных шагов»)
        lo_r, hi_r = 1, top
        while lo_r < hi_r:
            mid = (lo_r + hi_r + 1) // 2
            r = rnd(f["agg"], mid)
            if r is None or r[0] > ts_hi:
                hi_r = mid - 1
            else:
                lo_r = mid
        r_id, pts = lo_r, []
        while r_id > 0:
            r = rnd(f["agg"], r_id)
            if r is None:
                break
            pts.append(r)
            if r[0] < ts_lo:
                break
            r_id -= 1
        print(f"  раунды {f['desc']}: {len(pts)}", flush=True)
        pts.sort()
        f["pts"] = pts
    print("\nфиды:")
    for a, f in feeds.items():
        print(f"  {a} {f['desc']!r} {f['kind']} раундов в окне {len([p for p in f.get('pts', []) if p[0] >= ts_lo])}")
    print(f"\nрынки (опасный шаг — рост цены залога > {SAFETY:.1%} за одно обновление не-Dual фида):")
    tot_n = sum(r[3] for r in rows)
    risky_n = unknown_n = 0
    for mid, csym, lsym, n, repaid, oracle, parts in rows:
        other, risky, unknown = [], False, False
        for g, (a, e) in parts.items():
            if "VAULT" in g:
                other.append(f"{g} (вольт, растёт медленно)")
                continue
            f = feeds[a]
            if f["kind"] == "dual":
                other.append(f"{g}={f['desc']} Dual")
                continue
            pts = [p for p in f.get("pts", [])]
            # ревью 16.12: фид без агрегатора (не Chainlink) или без точки не позже начала окна — «не посчитано»,
            # а не «0 опасных шагов»
            if not f["agg"] or not pts or pts[0][0] > ts_lo:
                other.append(f"{g}={f['desc']} [{f['kind']}] НЕ ПОСЧИТАНО (нет агрегатора или раундов до окна)")
                unknown = True
                continue
            steps = [((b[1] / a_[1]) ** e - 1.0, b[0]) for a_, b in zip(pts, pts[1:]) if a_[1] > 0 and b[0] >= ts_lo]
            bad = [s for s in steps if s[0] > SAFETY]
            mx = max((s[0] for s in steps), default=0.0)
            other.append(f"{g}={f['desc']} [{f['kind']}] обновлений {len(steps)}, рост цены > 0.2%: {len(bad)}, "
                         f"макс шаг {mx:+.3%}")
            risky = risky or bool(bad)
        risky_n += n if risky else 0
        unknown_n += n if unknown and not risky else 0
        duals = [g for g, (a, _e) in parts.items() if "FEED" in g and feeds[a]["kind"] == "dual"]
        print(f"  {csym}/{lsym} {mid[:10]} ликвидаций {n} | Dual {len(duals)} | " + "; ".join(other))
    print(f"\nликвидаций на рынках с опасными шагами: {risky_n} из {tot_n}; с непосчитанным фидом: {unknown_n}")
    print("(опасный — один шаг > 0.2%; рост из нескольких шагов за окно не учтён — нижняя граница)")
    hours = (ts_hi - ts_lo) / 3600
    for a, f in feeds.items():
        if f["kind"] == "dual" or not f.get("pts"):
            continue
        ups = []
        for g_e in (1, -1):
            pts = f["pts"]
            c = sum(1 for x, y in zip(pts, pts[1:]) if x[1] > 0 and y[0] >= ts_lo and (y[1] / x[1]) ** g_e - 1 > SAFETY)
            ups.append(c)
        for wname, wsec in WINDOWS.items():
            print(f"  {f['desc']}: ожидаемое число опасных шагов за окно {wname}: как базы {ups[0] * wsec / (hours * 3600):.2e}, "
                  f"как котировки {ups[1] * wsec / (hours * 3600):.2e}")


if __name__ == "__main__":
    main()
