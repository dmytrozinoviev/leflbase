#!/usr/bin/env python3
"""G4 — книга заёмщиков сети сейчас и кривая удара (R2), как H4/A4: что будет ликвидироваться в следующий удар.

  1. Заёмщики — вся история Borrow каждого Aave-пула из G1 и Morpho (с блока развёртывания: бисекция getCode).
  2. Aave (v3 и форки v2): getUserAccountData → долг ≥ --min-debt → балансы aToken/variableDebt по резервам
     (адреса из getReserveData: v3 — слова 8/10, v2 — 7/9), getUserConfiguration, цены оракула пула (единица —
     BASE_CURRENCY_UNIT, иначе по стейблу); калибровка k = HF·долг / Σ(залог·цена·LT) ловит e-mode.
  3. Morpho — h4_book.morpho_book (position, цена оракула рынка, DefiLlama для токена долга).
  4. Удар −5…−40%: A — главное семейство сети (Monad: MON, Mantle: ETH-семейство вкл. mETH/cmETH, Gnosis: GNO),
     B — все волатильные. Премия: Aave — close factor 50% (100% при HF < 0.95), бонус крупнейшего залога;
     Morpho — долг × (LIF − 1).

    python g4_book.py --chains ../chains.json --chain 100 --g1 g1.json --out @DIR@/g4.json.gz
"""
import argparse
import gzip
import json
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from p2lib import NET, S, T, addr, chain, h4, log, pad, words

AAVE_BORROW = T("Borrow(address,address,address,uint256,uint8,uint256,uint16)")        # v3
AAVE2_BORROW = T("Borrow(address,address,address,uint256,uint256,uint256,uint16)")     # v2
MORPHO_BORROW = T("Borrow(bytes32,address,address,address,uint256,uint256)")
SHOCKS = h4.SHOCKS
mcall, u = h4.mcall, h4.u


def deploy_block(c, a, hd):
    lo, hi = 1, hd
    try:
        if len(c.rpc("eth_getCode", [a, hex(lo)], tries=4)) > 2:
            return 1
        while hi - lo > 1000:
            m = (lo + hi) // 2
            if len(c.rpc("eth_getCode", [a, hex(m)], tries=6)) > 2:
                hi = m
            else:
                lo = m
        return lo
    except Exception as e:                              # noqa: BLE001 — узел без архива: с генезиса
        log(f"бисекция {a[:10]}: {str(e)[:60]} → с 1")
        return 1


def borrowers(c, emitters, morpho, lo, hd):
    win = max(w for _, w in c.log_nodes)
    nodes = [x for x, w in c.log_nodes if w == win] or [x for x, _ in c.log_nodes]
    small = [x for x, _ in c.log_nodes]
    users, pairs = defaultdict(set), set()
    rng = list(range(lo, hd + 1, win))
    done = [0]
    skipped = []
    addrs = list(emitters) + ([morpho] if morpho else [])

    def one(b):
        flt = {"fromBlock": hex(b), "toBlock": hex(min(hd, b + win - 1)), "address": addrs,
               "topics": [[AAVE_BORROW, AAVE2_BORROW, MORPHO_BORROW]]}
        try:
            r = c.rpc("eth_getLogs", [flt], nodes=nodes, tries=8, timeout=60)
        except Exception as e:                          # noqa: BLE001
            log(f"getLogs {b:,}: {str(e)[:60]} → дробим по 1/10")
            r, step = [], max(1, win // 10)
            for bb in range(b, min(hd, b + win - 1) + 1, step):
                try:
                    r += c.rpc("eth_getLogs", [dict(flt, fromBlock=hex(bb), toBlock=hex(min(hd, b + win - 1, bb + step - 1)))],
                           nodes=small, tries=12, timeout=60)
                except Exception as e2:                 # noqa: BLE001 — окно не отдаёт ни один узел: пропуск с записью
                    log(f"getLogs {bb:,}: пропуск окна ({str(e2)[:50]})")
                    skipped.append(bb)
        done[0] += 1
        if done[0] % 500 == 0:
            log(f"Borrow getLogs {done[0]}/{len(rng)}")
        return r
    with ThreadPoolExecutor(4) as ex:
        for lg in ex.map(one, rng):
            for x in lg:
                em = x["address"].lower()
                if em == morpho:
                    pairs.add((x["topics"][1], addr(x["topics"][2])))
                else:
                    users[em].add(addr(x["topics"][2]))
    if skipped:
        log(f"пропущено окон: {len(skipped)} (первое {skipped[0]:,})")
    return users, pairs


def aave_book(c, info, users, min_debt):
    pool, orc = info["pool"], info["oracle"]
    res = [dict(r) for r in info["reserves"]]
    unit = None
    try:
        unit = int(c.call(orc, S("BASE_CURRENCY_UNIT()"))[:66], 16)
    except Exception:                                   # noqa: BLE001
        pass
    for r in res:
        w = words(c.call(pool, S("getReserveData(address)") + pad(r["asset"])))
        # v3: [0]config [1]liqIdx [2]liqRate [3]varIdx [4]varRate [5]stRate [6]ts [7]id [8]aToken [9]stDebt [10]varDebt
        # v2: [0]config [1]liqIdx [2]varIdx [3]liqRate [4]varRate [5]stRate [6]ts [7]aToken [8]stDebt [9]varDebt [10]irs
        v3 = int(w[7], 16) < 256
        r["aToken"], r["vDebt"] = (addr(w[8]), addr(w[10])) if v3 else (addr(w[7]), addr(w[9]))
        r["dec"] = c.tok_meta(r["asset"])[0]
        r["praw"] = int(c.call(orc, S("getAssetPrice(address)") + pad(r["asset"]))[:66], 16)
    if not unit:
        st_ = [r["praw"] for r in res if any(k in (r["sym"] or "").upper() for k in ("USDC", "USDT", "DAI"))]
        unit = 10 ** 18 if st_ and min(st_) > 1e12 else 10 ** 8
    for r in res:
        r["price"] = r["praw"] / unit
    U = sorted(users)
    acc = mcall(c, [(pool, S("getUserAccountData(address)") + pad(x)) for x in U])
    big = [(x, a) for x, a in zip(U, acc) if a and u(a, 1) / unit >= min_debt]
    log(f"пул {pool[:10]}: заёмщиков в истории {len(U)}, с долгом ≥ ${min_debt}: {len(big)} (единица цены {unit:.0e})")
    calls = []
    for x, _ in big:
        calls.append((pool, S("getUserConfiguration(address)") + pad(x)))
        for r in res:
            calls += [(r["aToken"], S("balanceOf(address)") + pad(x)), (r["vDebt"], S("balanceOf(address)") + pad(x))]
    out = mcall(c, calls, batch=200)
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


def llama_px(llama, tokens):
    px = {}
    keys = [f"{llama}:{t}" for t in tokens]
    for i in range(0, len(keys), 60):
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                "https://coins.llama.fi/prices/current/" + ",".join(keys[i:i + 60]),
                headers={"User-Agent": "radar-research"}), timeout=30).read())["coins"]
            for k, v in d.items():
                px[k.split(":")[1].lower()] = v["price"]
        except Exception:                               # noqa: BLE001
            pass
    return px


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--g1", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-debt", type=float, default=50)
    ap.add_argument("--users-cache")
    a = ap.parse_args()
    c = chain(a.chains, a.chain)
    net = NET[a.chain]
    g1 = json.load(open(a.g1))
    hd = c.head()
    pools = {p["pool"]: p for p in g1["aave"] if p.get("oracle") and p["reserves"]}
    morpho = net["morpho"]
    if a.users_cache:
        try:
            uc = json.load(open(a.users_cache))
            users = defaultdict(set, {k: set(v) for k, v in uc["users"].items()})
            pairs = {tuple(x) for x in uc["pairs"]}
        except FileNotFoundError:
            uc = None
    else:
        uc = None
    if uc is None:
        lo = min(deploy_block(c, x, hd) for x in list(pools) + ([morpho] if morpho else []))
        log(f"{c.name}: head {hd:,}, Borrow с блока {lo:,}, узлы логов {c.log_nodes}")
        users, pairs = borrowers(c, pools, morpho, lo, hd)
        if a.users_cache:
            json.dump({"users": {k: sorted(v) for k, v in users.items()}, "pairs": sorted(pairs)}, open(a.users_cache, "w"))
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": hd, "aave": {}, "morpho": []}
    for pool, info in pools.items():
        nm = f"{info.get('market_id') or 'aave'} {pool[:8]}"
        try:
            res["aave"][nm] = aave_book(c, info, users.get(pool, set()), a.min_debt)
        except Exception as e:                          # noqa: BLE001
            log(f"книга {nm}: {str(e)[:100]}")
    if morpho and pairs:
        loans = set()
        for m in {i for i, _ in pairs}:
            try:
                loans.add(addr(words(c.call(morpho, S("idToMarketParams(bytes32)") + m[2:]))[0]))
            except Exception:                           # noqa: BLE001
                pass
        res["morpho"] = h4.morpho_book(c, pairs, None, llama_px(net["llama"], sorted(loans)), a.min_debt, log)
    json.dump(res, gzip.open(a.out, "wt"))

    print(f"G4 книга {net['name']} на latest (блок {hd:,}), {res['generated']}; позиции с долгом ≥ ${a.min_debt:.0f}")
    books = [(nm, p, h4.aave_shock) for nm, p in res["aave"].items()] + ([("Morpho", res["morpho"], h4.morpho_shock)] if morpho else [])
    for nm, pos, fn in books:
        D = sum(sum(v for _, v in p["debt"]) if isinstance(p["debt"], list) else p["debt"] for p in pos)
        ld0, pr0 = fn(pos, 0, "A")
        print(f"\n{nm}: позиций {len(pos)}, долг ${D:,.0f}; ликвидируемо сейчас: долг ${ld0:,.0f}, премия ${pr0:,.0f}")
        for scen, lab in (("A", f"семейство {net['main']}"), ("B", "все волатильные")):
            print(f"  удар {lab} (долг к ликв./премия): " + " · ".join(
                f"−{s:.0%}: ${fn(pos, s, scen)[0] / 1e3:,.0f}k/${fn(pos, s, scen)[1] / 1e3:,.1f}k" for s in SHOCKS))
    print("\nИТОГО премия по удару: " + " | ".join(
        f"{lab}: " + ", ".join(f"−{s:.0%} ${sum(fn(pos, s, k)[1] for _, pos, fn in books) / 1e3:,.1f}k" for s in SHOCKS)
        for k, lab in (("A", net["main"]), ("B", "все"))))
    # из чего книга: долг по залогу (крупнейший залог позиции)
    agg = defaultdict(float)
    for nm, pos, fn in books:
        for p in pos:
            if isinstance(p["debt"], list):
                if p["coll"]:
                    agg[max(p["coll"], key=lambda z: z[1])[0]] += sum(v for _, v in p["debt"])
            else:
                agg[p["cs"]] += p["debt"]
    print("долг по главному залогу позиции: " + ", ".join(f"{k} ${v / 1e6:,.1f}M" for k, v in sorted(agg.items(), key=lambda kv: -kv[1])[:10]))


if __name__ == "__main__":
    main()
