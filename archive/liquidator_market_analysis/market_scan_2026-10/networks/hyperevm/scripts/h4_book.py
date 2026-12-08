#!/usr/bin/env python3
"""H4 — книга заёмщиков HyperEVM сейчас и кривая удара (README §3, R2).

Есть ли что ликвидировать в следующий удар по HYPE: позиции HyperLend / HypurrFi (Aave-форки) и Morpho на latest,
HF и премия к ликвидации при падении цены на −5…−40%.

  1. Заёмщики — из истории Borrow (с генезиса, getLogs с адресом пулов и Morpho; окно sentio 10k блоков):
     Aave Borrow → onBehalfOf (topic2); Morpho Borrow → (id, onBehalf).
  2. Aave-форк: getUserAccountData (Multicall3) → долг > --min-debt → балансы aToken/variableDebt по резервам,
     getUserConfiguration (бит 2i+1 = залог включён), цены — оракул пула (8 знаков). Ликвидационный порог по
     резервам — конфиг; e-mode и прочее учитывает калибровка k = HF·долг / Σ(залог·цена·LT) на текущих ценах.
  3. Morpho: position(id, user) → borrowShares/collateral; market() для перевода долей; цена — оракул рынка (1e36);
     цена токена долга в $ — DefiLlama current.
  4. Удар: A — семейство HYPE (WHYPE, kHYPE, wstHYPE, beHYPE, lstHYPE, LHYPE, PT-*HYPE) −s; B — все волатильные
     (HYPE, BTC, ETH, SOL, прочие не-стейблы) −s. Пары внутри семейства (kHYPE/WHYPE) от удара не меняются.
     Премия: Aave — close factor 50% (100% при HF < 0.95), бонус самого крупного залога, не больше этого залога;
     Morpho — весь долг × (LIF − 1), не больше залога.

    python h4_book.py --chains ../chains.json --h1 h1_census.json --out @DIR@/h4_book.json.gz
"""
import argparse
import gzip
import json
import os
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ms_scan import Chain, S, T, addr, pad, words  # noqa: E402

MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
MORPHO = "0x68e37de8d93d3496ae143f2e900490f6280c57cd"
POOLS = {"0x00a89d7a5a02160f20150ebea7a2b5e4879a1a8b": "HyperLend", "0xcecce0eb9dd2ef7996e01e25dd70e461f918a14b": "HypurrFi"}
AAVE_BORROW = T("Borrow(address,address,address,uint256,uint8,uint256,uint16)")
MORPHO_BORROW = T("Borrow(bytes32,address,address,address,uint256,uint256)")
STABLE = ("USD", "DAI", "USR", "FEUSD", "THBILL", "XAUT")   # подстроки символа → не волатильный
SHOCKS = (0.05, 0.10, 0.15, 0.20, 0.30, 0.40)


def fam(sym):
    s = (sym or "").upper()
    if "HYPE" in s:
        return "HYPE"
    if any(k in s for k in STABLE):
        return "STABLE"
    for k in ("BTC", "ETH", "SOL"):
        if k in s:
            return k
    return "OTHER"


def shocked(sym, s, scen):
    f = fam(sym)
    if f == "STABLE":
        return 1.0
    if scen == "A":
        return 1 - s if f == "HYPE" else 1.0
    return 1 - s


def mcall(c, calls, batch=300):
    """[(to, data)] → [bytes|None] через Multicall3.aggregate3 (allowFailure)."""
    out = []
    sel = S("aggregate3((address,bool,bytes)[])")
    for i in range(0, len(calls), batch):
        chunk = calls[i:i + batch]
        data = sel + encode(["(address,bool,bytes)[]"], [[(t, True, bytes.fromhex(d[2:])) for t, d in chunk]]).hex()
        r = c.rpc("eth_call", [{"to": MC3, "data": data}, "latest"], tries=6, timeout=60)
        res = decode(["(bool,bytes)[]"], bytes.fromhex(r[2:]))[0]
        out += [b if ok else None for ok, b in res]
    return out


def u(b, i=0):
    return int.from_bytes(b[32 * i:32 * i + 32], "big") if b and len(b) >= 32 * (i + 1) else 0


def borrowers(c, lo, hi, win, log, small):
    pairs, users = set(), defaultdict(set)
    rng = list(range(lo, hi + 1, win))
    done = [0]

    def one(b):
        flt = {"fromBlock": hex(b), "toBlock": hex(min(hi, b + win - 1)), "address": list(POOLS) + [MORPHO],
               "topics": [[AAVE_BORROW, MORPHO_BORROW]]}
        try:
            r = c.rpc("eth_getLogs", [flt], nodes=[u_ for u_, _ in c.log_nodes], tries=8, timeout=60)
        except Exception as e:                          # noqa: BLE001 — окно не прошло: по 1000 блоков на всех узлах
            log(f"getLogs {b:,}: {str(e)[:60]} → по 1000")
            r = []
            for bb in range(b, min(hi, b + win - 1) + 1, 1000):
                f2 = dict(flt, fromBlock=hex(bb), toBlock=hex(min(hi, b + win - 1, bb + 999)))
                r += c.rpc("eth_getLogs", [f2], nodes=small, tries=10, timeout=60)
        done[0] += 1
        if done[0] % 500 == 0:
            log(f"Borrow getLogs {done[0]}/{len(rng)}")
        return r
    with ThreadPoolExecutor(4) as ex:
        for lg in ex.map(one, rng):
            for x in lg:
                em = x["address"].lower()
                if em == MORPHO:
                    pairs.add((x["topics"][1], addr(x["topics"][2])))
                else:
                    users[em].add(addr(x["topics"][2]))
    return users, pairs


def llama_px(tokens):
    px = {}
    keys = [f"hyperliquid:{t}" for t in tokens]
    for i in range(0, len(keys), 60):
        url = "https://coins.llama.fi/prices/current/" + ",".join(keys[i:i + 60])
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "radar-research"}),
                                                  timeout=30).read())["coins"]
            for k, v in d.items():
                px[k.split(":")[1].lower()] = v["price"]
        except Exception:                               # noqa: BLE001
            pass
    return px


def aave_book(c, pool, info, users, min_debt, log):
    prov = info["provider"]
    dp = addr(c.call(prov, S("getPoolDataProvider()")))
    res = [r for r in info["reserves"]]
    for r in res:
        w = words(c.call(dp, S("getReserveTokensAddresses(address)") + pad(r["asset"])))
        r["aToken"], r["vDebt"] = addr(w[0]), addr(w[2])
        r["dec"] = c.tok_meta(r["asset"])[0]
        r["price"] = int(c.call(info["oracle"], S("getAssetPrice(address)") + pad(r["asset"]))[:66], 16) / 1e8
    U = sorted(users)
    acc = mcall(c, [(pool, S("getUserAccountData(address)") + pad(x)) for x in U])
    big = [(x, a) for x, a in zip(U, acc) if a and u(a, 1) / 1e8 >= min_debt]
    log(f"{POOLS[pool]}: заёмщиков в истории {len(U)}, с долгом ≥ ${min_debt}: {len(big)}")
    calls = []
    for x, _ in big:
        calls.append((pool, S("getUserConfiguration(address)") + pad(x)))
        for r in res:
            calls += [(r["aToken"], S("balanceOf(address)") + pad(x)), (r["vDebt"], S("balanceOf(address)") + pad(x))]
    out = mcall(c, calls)
    pos, k = [], 0
    for x, a in big:
        cfgb = u(out[k]); k += 1
        coll, debt = [], []
        for i, r in enumerate(res):
            ab, db = u(out[k]) / 10 ** r["dec"], u(out[k + 1]) / 10 ** r["dec"]; k += 2
            if ab and (cfgb >> (2 * i + 1)) & 1 and r["lt"]:
                coll.append((r["sym"], ab * r["price"], r["lt"] / 1e4, r["bonus"] / 1e4 - 1))
            if db:
                debt.append((r["sym"], db * r["price"]))
        hf = u(a, 5) / 1e18
        D = sum(v for _, v in debt)
        W = sum(v * lt for _, v, lt, _ in coll)
        pos.append({"user": x, "hf": hf, "debt": debt, "coll": coll, "k": (hf * D / W) if W and D else 1.0})
    return pos


def aave_shock(pos, s, scen):
    liq_debt = prem = 0.0
    for p in pos:
        D = sum(v * (1 if s == 0 else shocked(sym, s, scen)) for sym, v in p["debt"])
        if not D or not p["coll"]:
            continue
        cv = [(sym, v * (1 if s == 0 else shocked(sym, s, scen)), lt, b) for sym, v, lt, b in p["coll"]]
        hf = p["k"] * sum(v * lt for _, v, lt, _ in cv) / D
        if hf >= 1:
            continue
        cf = 1.0 if hf < 0.95 else 0.5
        sym, v, lt, b = max(cv, key=lambda z: z[1])
        rep = min(D * cf, v / (1 + b))
        liq_debt += rep
        prem += rep * b
    return liq_debt, prem


def morpho_book(c, pairs, h1, px, min_debt, log):
    mk = {}
    for m in {i for i, _ in pairs}:
        try:
            p = words(c.call(MORPHO, S("idToMarketParams(bytes32)") + m[2:]))
            st = words(c.call(MORPHO, S("market(bytes32)") + m[2:]))
            loan, coll = addr(p[0]), addr(p[1])
            lltv = int(p[4], 16) / 1e18
            if not lltv or int(st[2], 16) == 0:
                continue
            mk[m] = {"loan": loan, "coll": coll, "oracle": addr(p[2]), "lltv": lltv,
                     "lif": min(1.15, 1 / (0.3 * lltv + 0.7)), "tba": int(st[2], 16), "tbs": int(st[3], 16),
                     "ld": c.tok_meta(loan)[0], "ls": c.tok_meta(loan)[1], "cd": c.tok_meta(coll)[0], "cs": c.tok_meta(coll)[1]}
            mk[m]["price"] = int(c.call(addr(p[2]), S("price()"))[:66], 16)
        except Exception as e:                          # noqa: BLE001
            log(f"morpho рынок {m[:10]}: {str(e)[:80]}")
            mk.pop(m, None)
    P = [(m, x) for m, x in pairs if m in mk]
    out = mcall(c, [(MORPHO, S("position(bytes32,address)") + m[2:] + pad(x)) for m, x in P])
    pos = []
    for (m, x), b in zip(P, out):
        if not b:
            continue
        M = mk[m]
        bs, col = u(b, 1), u(b, 2)
        if not bs:
            continue
        debt_tok = bs * (M["tba"] + 1) / (M["tbs"] + 10 ** 6) / 10 ** M["ld"]
        lpx = px.get(M["loan"])
        if lpx is None:
            continue
        coll_in_loan = col * M["price"] / 1e36 / 10 ** M["ld"]
        D = debt_tok * lpx
        if D < min_debt:
            continue
        pos.append({"market": m, "pair": f"{M['cs']}/{M['ls']}", "cs": M["cs"], "ls": M["ls"], "debt": D,
                    "coll": coll_in_loan * lpx, "lltv": M["lltv"], "lif": M["lif"], "ltv": D / (coll_in_loan * lpx) if coll_in_loan else 9})
    log(f"Morpho: рынков {len(mk)}, пар (рынок, заёмщик) {len(pairs)}, позиций с долгом ≥ ${min_debt}: {len(pos)}")
    return pos


def morpho_shock(pos, s, scen):
    liq_debt = prem = 0.0
    for p in pos:
        fc, fl = shocked(p["cs"], s, scen), shocked(p["ls"], s, scen)
        if fam(p["cs"]) == fam(p["ls"]) and fam(p["cs"]) != "OTHER":
            fc = fl = 1.0                               # пара внутри семейства: курс не меняется
        D, C = p["debt"] * fl, p["coll"] * fc
        if C and D / C <= p["lltv"]:
            continue
        rep = min(D, C / p["lif"])
        liq_debt += rep
        prem += rep * (p["lif"] - 1)
    return liq_debt, prem


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--h1", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-debt", type=float, default=50)
    ap.add_argument("--nodes", default="sentio,stakely,publicnode,drpc")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["999"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(999, cfg, log)
    c.call_nodes = [x for x in c.call_nodes if any(k in x for k in a.nodes.split(","))]
    c.log_nodes = [(x, w) for x, w in c.log_nodes if "sentio" in x] or c.log_nodes
    h1 = json.load(open(a.h1))
    hd = c.head()
    win = max(w for _, w in c.log_nodes)
    log(f"head {hd:,}, окно логов {win}, узлы логов {c.log_nodes}")
    small = [n["url"] for n in cfg["nodes"] if n.get("logs_hist") and n.get("logs_window", 0) >= 1000
             and "hypurrscan" not in n["url"]]
    users, pairs = borrowers(c, 1, hd, win, log, small)
    info = {p["pool"]: p for p in h1["aave"]}
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": hd, "aave": {}, "morpho": []}
    for pool, nm in POOLS.items():
        res["aave"][nm] = aave_book(c, pool, info[pool], users[pool], a.min_debt, log)
    mk_loans = set()
    for m in {i for i, _ in pairs}:
        try:
            mk_loans.add(addr(words(c.call(MORPHO, S("idToMarketParams(bytes32)") + m[2:]))[0]))
        except Exception:                               # noqa: BLE001
            pass
    px = llama_px(sorted(mk_loans))
    res["morpho"] = morpho_book(c, pairs, h1, px, a.min_debt, log)
    json.dump(res, gzip.open(a.out, "wt"))

    print(f"H4 книга HyperEVM на latest (блок {hd:,}), {res['generated']}; позиции с долгом ≥ ${a.min_debt:.0f}")
    books = [(nm, p, aave_shock) for nm, p in res["aave"].items()] + [("Morpho", res["morpho"], morpho_shock)]
    for nm, pos, fn in books:
        D = sum(sum(v for _, v in p["debt"]) if isinstance(p["debt"], list) else p["debt"] for p in pos)
        ld0, pr0 = fn(pos, 0, "A")
        print(f"\n{nm}: позиций {len(pos)}, долг ${D:,.0f}; ликвидируемо сейчас: долг ${ld0:,.0f}, премия ${pr0:,.0f}")
        for scen, lab in (("A", "HYPE-семейство"), ("B", "все волатильные")):
            row = []
            for s in SHOCKS:
                ld, pr = fn(pos, s, scen)
                row.append(f"−{s:.0%}: ${ld / 1e3:,.0f}k/${pr / 1e3:,.1f}k")
            print(f"  удар {lab} (долг к ликв./премия): " + " · ".join(row))
    tot = {}
    for scen in ("A", "B"):
        tot[scen] = [sum(fn(pos, s, scen)[1] for _, pos, fn in books) for s in SHOCKS]
    print("\nИТОГО премия по удару: " + " | ".join(
        f"{lab}: " + ", ".join(f"−{s:.0%} ${v / 1e3:,.0f}k" for s, v in zip(SHOCKS, tot[k]))
        for k, lab in (("A", "HYPE"), ("B", "все"))))


if __name__ == "__main__":
    main()
