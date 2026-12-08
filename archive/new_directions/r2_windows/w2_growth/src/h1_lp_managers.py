#!/usr/bin/env python3
"""R2 W2 H1 — кто такие «LP-менеджеры» из С2 §8 (Base, выборки S8 21–28.10) и открыт ли нам их заработок.

Разовый разбор, не проба:
  1. из `txs_base.jsonl.gz` всех дней берём tx к контрактам, размеченным LP в `lp_contracts_base.json` (С2 §8);
     по контракту: дни, tx (×20 — выборка S8 = каждый 20-й блок), ключи, «валово» по дельтам (только для сравнения с С2);
  2. семья контракта: минимальный прокси EIP-1167 → адрес реализации, иначе длина байткода;
  3. возраст: блок появления кода (бинпоиск eth_getCode), первый tx ключа (бинпоиск nonce);
  4. открыт ли вызов: та же tx через eth_call на блоке b−1 от исходного ключа и от случайного адреса.
Доход менеджера по дельтам не меряем — это движение капитала владельца (вывод/довнесение), а не PnL (см. отчёт h1 §2).

    python h1_lp_managers.py --s8 ../../w1_denim/data/w1_s8 --out DIR
"""
import argparse
import collections
import glob
import gzip
import json
import os
import sys
import time
import urllib.request

RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://1rpc.io/base", "https://base.drpc.org"]
CLONE = "0x363d3d373d3d3d363d73"                       # EIP-1167
RND = "0x1111111111111111111111111111111111111234"
SAMPLE_K = 20                                          # S8: шаг выборки блоков


def rpc(m, p, tries=4):
    for k in range(tries):
        try:
            r = urllib.request.Request(RPCS[k % len(RPCS)], headers={"Content-Type": "application/json", "User-Agent": "curl/8"},
                                       data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode())
            d = json.load(urllib.request.urlopen(r, timeout=10))
            if "result" in d:
                return d["result"]
            if m == "eth_call":
                return d                                  # ревёрт — ответ, а не сбой
        except Exception:                                 # noqa: BLE001
            time.sleep(0.5)
    return None


def aggregate(s8):
    sys.path.insert(0, os.path.join(s8, "..", "..", "src"))
    import s8_daily as S                                  # те же цены и фильтр тонких токенов, что в С2
    lp = {a for a, v in json.load(open(f"{s8}/lp_contracts_base.json")).items() if v}
    op = collections.defaultdict(lambda: {"days": set(), "n": 0, "keys": set(), "gross": 0.0, "x": []})
    for d in sorted(glob.glob(f"{s8}/2026-10-2*")):
        px = json.load(open(f"{d}/prices_base.json"))
        for line in gzip.open(f"{d}/txs_base.jsonl.gz", "rt"):
            r = json.loads(line)
            if r["t"] not in lp:
                continue
            o = op[r["t"]]
            o["days"].add(os.path.basename(d))
            o["keys"].add(r["f"])
            if r["k"] in ("arb", "lp"):
                o["n"] += SAMPLE_K
                o["gross"] += sum(v for v in (S.usd(px, t, a) for t, a in r.get("d", {}).items()) if v) * SAMPLE_K
                if len(o["x"]) < 3:
                    o["x"].append(r["x"])
    return [{"a": a, "days": len(o["days"]), "n": o["n"], "keys": sorted(o["keys"]), "gross": round(o["gross"]), "x": o["x"]}
            for a, o in op.items()]


def family(a):
    c = rpc("eth_getCode", [a, "latest"]) or "0x"
    return "0x" + c[22:62] if len(c) == 92 and c.startswith(CLONE) else f"code{len(c) // 2 - 1}"


def first_block(pred, tip):
    lo, hi = 0, tip
    while hi - lo > 1:
        m = (lo + hi) // 2
        lo, hi = (lo, m) if pred(m) else (m, hi)
    return hi


def code_age(a, tip):
    return round((tip - first_block(lambda b: (rpc("eth_getCode", [a, hex(b)]) or "0x") != "0x", tip)) * 2 / 86400, 1)


def key_age(k, tip):
    return round((tip - first_block(lambda b: int(rpc("eth_getTransactionCount", [k, hex(b)]) or "0x0", 16) > 0, tip)) * 2 / 86400)


def open_call(h):
    t = rpc("eth_getTransactionByHash", [h])
    b = hex(int(t["blockNumber"], 16) - 1)
    res = {}
    for who in (t["from"], RND):
        r = rpc("eth_call", [{"from": who, "to": t["to"], "data": t["input"], "gas": hex(8_000_000)}, b])
        res["own" if who == t["from"] else "rand"] = isinstance(r, str)
    return t["input"][:10], t["from"], res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--s8", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rows = aggregate(a.s8)
    for z in rows:
        z["fam"] = family(z["a"])
    tip = int(rpc("eth_blockNumber", []), 16)
    fam = collections.defaultdict(list)
    for z in rows:
        fam[z["fam"]].append(z)
    out = []
    for f, zs in sorted(fam.items(), key=lambda kv: -len(kv[1])):
        keys = collections.Counter(k for z in zs for k in z["keys"])
        rec = {"fam": f, "contracts": len(zs), "keys": len(keys), "tx_8d": sum(z["n"] for z in zs),
               "gross_delta_8d": sum(z["gross"] for z in zs), "one_key": sum(len(z["keys"]) == 1 for z in zs)}
        if len(zs) >= 5 or rec["gross_delta_8d"] > 5000:
            sel, frm, res = open_call(zs[0]["x"][0])
            top = keys.most_common(1)[0][0]
            rec.update(sel=sel, open_rand=res["rand"], own_ok=res["own"],
                       top_key=top, top_key_nonce=int(rpc("eth_getTransactionCount", [top, "latest"]), 16),
                       top_key_age_d=key_age(top, tip),
                       code_age_d=sorted(code_age(z["a"], tip) for z in zs[:6]) if not f.startswith("0x")
                       else [code_age(f, tip)])
        out.append(rec)
        print(json.dumps(rec), flush=True)
    json.dump({"contracts": rows, "families": out}, open(f"{a.out}/h1_lp_managers.json", "w"))


if __name__ == "__main__":
    main()
