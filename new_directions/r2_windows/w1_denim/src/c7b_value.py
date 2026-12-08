"""С7б: $-оценка ликвидаций Morpho из rows.json С7 по классам «событие → ликвидация».

Для каждой ликвидации — квитанция, лог Liquidate (repaidAssets, seizedAssets), параметры рынка
(idToMarketParams), цены DefiLlama на текущий момент (оценка, не цена на блок). Приз = seized·Pc − repaid·Pl.
Классы — как в c7_standing.py. Вывод — report_value.txt в каталоге прогона.
Запуск: python c7b_value.py --run ~/research/runs/w1_c7_20261104_2009
"""
import argparse
import json
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

RPCS = ["https://base.gateway.tenderly.co", "https://base.drpc.org", "https://mainnet.base.org"]
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
SEL_MP = "0x2c3c9157"  # idToMarketParams(bytes32)
SEL_DEC = "0x313ce567"
SEL_SYM = "0x95d89b41"
OUR_PREFIX = "0x27c5fa31"


def rpc(method, params):
    last = None
    for _ in range(4):
        for u in RPCS:
            try:
                req = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                             {"Content-Type": "application/json", "User-Agent": "radar-research"})
                r = json.load(urllib.request.urlopen(req, timeout=20))
                if "result" in r and r["result"] is not None:
                    return r["result"]
                last = r.get("error")
            except Exception as e:
                last = e
        time.sleep(2)
    raise RuntimeError(f"{method}: {last}")


def call(to, data):
    return rpc("eth_call", [{"to": to, "data": data}, "latest"])


def words(h):
    h = h[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def classify(r):
    if "ev_kind" not in r:
        return "без события ≤30 бл."
    if r["dblk"] == 0:
        if "dfb" not in r:
            return f"{r['ev_kind']}: тот же блок, фб ?"
        return f"{r['ev_kind']}: тот же блок, " + ("ТОТ ЖЕ флешблок" if r["dfb"] == 0 else ("k+1" if r["dfb"] == 1 else "k+2+"))
    return f"{r['ev_kind']}: +{min(r['dblk'], 3)}{'+' if r['dblk'] >= 3 else ''} бл."


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    a = ap.parse_args()
    d = json.load(open(f"{a.run}/rows.json"))
    rows = d["rows"]
    hrs = (d["b1"] - d["b0"]) * 2 / 3600

    def rec(h):
        return h, rpc("eth_getTransactionReceipt", [h])
    with ThreadPoolExecutor(8) as ex:
        R = dict(ex.map(rec, sorted({r["tx"] for r in rows})))

    liq = defaultdict(list)  # tx → [(id, repaid, seized, bad)]
    for h, rc in R.items():
        for l in rc["logs"]:
            if l["address"].lower() == MORPHO and l["topics"][0] == T_LIQ:
                w = words(l["data"])
                liq[h].append((l["topics"][1], w[0], w[2], w[3]))

    mids = {x[0] for v in liq.values() for x in v}
    MP = {}
    for m in mids:
        w = words(call(MORPHO, SEL_MP + m[2:]))
        MP[m] = ("0x%040x" % w[0], "0x%040x" % w[1])  # loan, collateral
    toks = {t for p in MP.values() for t in p}
    DEC, SYM = {}, {}
    for t in toks:
        DEC[t] = int(call(t, SEL_DEC), 16)
        try:
            s = bytes.fromhex(call(t, SEL_SYM)[2:])
            SYM[t] = s[64:64 + int.from_bytes(s[32:64], "big")].decode(errors="ignore") if len(s) >= 64 else "?"
        except Exception:
            SYM[t] = "?"
    q = ",".join(f"base:{t}" for t in toks)
    px = json.load(urllib.request.urlopen(urllib.request.Request(
        f"https://coins.llama.fi/prices/current/{q}", headers={"User-Agent": "radar-research"}), timeout=30))["coins"]
    P = {t: (px.get(f"base:{t}") or {}).get("price") for t in toks}
    nopx = [SYM[t] for t in toks if P[t] is None]

    # rows.json С7 — строка на каждый лог Liquidate; в одной tx их бывает много → считаем по уникальным tx
    seen = set()
    uniq = []
    for r in rows:
        if r["tx"] not in seen:
            seen.add(r["tx"])
            uniq.append(r)
    rows = uniq
    for r in rows:
        r["nliq"] = len(liq.get(r["tx"], []))
        r["cls"] = "Atlas (metacall)" if r["atlas"] else classify(r)
        rep = prize = 0.0
        ok = True
        for m, ra, sa, bad in liq.get(r["tx"], []):
            lt, ct = MP[m]
            if P[lt] is None or P[ct] is None:
                ok = False
                continue
            rv = ra / 10 ** DEC[lt] * P[lt]
            sv = sa / 10 ** DEC[ct] * P[ct]
            rep += rv
            prize += sv - rv
        r["repaid_usd"], r["prize_usd"], r["px_ok"] = rep, prize, ok
        r["pair"] = ",".join(sorted({f"{SYM[MP[m][1]]}/{SYM[MP[m][0]]}" for m, *_ in liq.get(r["tx"], [])}))

    L = [f"С7б $-оценка ликвидаций Morpho (цены DefiLlama на {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}, "
         f"окно {hrs:.1f} ч; строки = уникальные tx, liq = число ликвидаций; приз = seized·Pc − repaid·Pl; без цены: {nopx or 'нет'})", ""]
    L.append(f"{'класс':<38} {'tx':>4} {'liq':>4} {'repaid $':>11} {'приз $':>9} {'приз $/сут':>10}  крупнейшие пары")
    by = defaultdict(list)
    for r in rows:
        by[r["cls"]].append(r)
    for c, rs in sorted(by.items(), key=lambda kv: -sum(x["prize_usd"] for x in kv[1])):
        pr = sum(x["prize_usd"] for x in rs)
        pc = Counter()
        for x in rs:
            pc[x["pair"]] += x["prize_usd"]
        top = ", ".join(f"{k} ${v:,.0f}" for k, v in pc.most_common(3))
        L.append(f"{c:<38} {len(rs):>4} {sum(x['nliq'] for x in rs):>4} {sum(x['repaid_usd'] for x in rs):>11,.0f} {pr:>9,.0f} {pr / hrs * 24:>10,.0f}  {top}")
    L.append("")
    L.append("не-Atlas по отправителю (приз $, класс, tip ниже события):")
    bs = defaultdict(list)
    for r in rows:
        if not r["atlas"]:
            bs[r["from"]].append(r)
    for s, rs in sorted(bs.items(), key=lambda kv: -sum(x["prize_usd"] for x in kv[1]))[:20]:
        below = sum(1 for x in rs if x.get("ev_tip") is not None and x["tip"] < x["ev_tip"])
        tag = " ← НАША V6" if rs[0]["to"].lower().startswith(OUR_PREFIX) else ""
        c = Counter(x["cls"] for x in rs).most_common(2)
        L.append(f"  {s[:10]} to={rs[0]['to'][:10]} tx={len(rs):>3} liq={sum(x['nliq'] for x in rs):>3} приз=${sum(x['prize_usd'] for x in rs):>8,.0f} "
                 f"tip<соб {below}/{len(rs)} nonce={d['nonce'].get(s)} | {c}{tag}")
    L.append("")
    L.append("тот же флешблок разлока — построчно (tip vs tip metacall, idx vs idx metacall):")
    for r in sorted([x for x in rows if x["cls"].endswith("ТОТ ЖЕ флешблок")], key=lambda x: -x["prize_usd"])[:30]:
        L.append(f"  {r['blk']} fb{r['fb']} idx {r['ev_idx']}→{r['idx']} tip {r['tip'] / 1e9:.4g} vs {r['ev_tip'] / 1e9:.4g} "
                 f"{r['from'][:10]}→{r['to'][:10]} liq={r['nliq']} ${r['prize_usd']:,.0f} {r['pair']}")
    open(f"{a.run}/report_value.txt", "w").write("\n".join(L) + "\n")
    json.dump(rows, open(f"{a.run}/rows_value.json", "w"))
    print("\n".join(L))


if __name__ == "__main__":
    sys.exit(main())
