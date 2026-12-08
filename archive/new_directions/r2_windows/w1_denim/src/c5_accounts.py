#!/usr/bin/env python3
"""R2 W1 С5 — заёмщики рынков «на блок» (Compound-v2-типа) из скана D4: кто станет ликвидируемым после Denim.

Вход — a_lending.json полного скана (c5_d4_scan.py). Заёмщики: Ionic — getAllBorrowers(), прочие comptroller-ы —
события Borrow за --days суток (drpc; ⚠ бесплатный тариф пропускает ~100 блоков, 1000 уже «over 10000» — на 29.10 гоняли --days 0).
По каждому счёту: getAccountLiquidity (запас/дефицит, $; у Ionic — в ETH, ×Chainlink), долги по рынкам ($, getAccountSnapshot), дни до дефицита сейчас и после Denim
(запас / рост долга в сутки при ставке рынка; после Denim ставка на блок ×10).

  python src/c5_accounts.py --lending <run>/a_lending.json --out @DIR@ [--days 180]
"""
import argparse, json, os, sys, time, urllib.request

RPCS = ["https://base.drpc.org", "https://mainnet.base.org"]
T_BORROW = "0x13ed6866d4e1ee6da46f845c46d7e54120883d75c5ea9a2dacc1c4ca8984ab80"  # Borrow(address,uint256,uint256,uint256)
ION = "0x05c9c6417f246600f8f5f49fca9ee991bff73d13"
ETH_USD = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
WETH = "0x4200000000000000000000000000000000000006"
BPY = 15768000           # 2-с блоки; после Denim — ×10


def log(m):
    print(time.strftime("%H:%M:%S"), m, file=sys.stderr, flush=True)


def rpc(method, params, tries=5):
    for i in range(tries):
        url = RPCS[i % len(RPCS)] if method == "eth_call" else RPCS[0]
        try:
            req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                         {"content-type": "application/json", "User-Agent": "r2-c5"})
            r = json.load(urllib.request.urlopen(req, timeout=30))
            if "result" in r:
                return r["result"]
            if "revert" in json.dumps(r.get("error", "")).lower():
                return None
        except Exception:
            pass
        time.sleep(1 + i)
    raise RuntimeError(f"{method} не ответил")


def ec(to, data):
    r = rpc("eth_call", [{"to": to, "data": data}, "latest"])
    return r if r and r != "0x" else None


def word(h, i=0):
    return int(h[2 + 64 * i:66 + 64 * i], 16) if h and len(h) >= 66 + 64 * i else None


def arg(a):
    return a[2:].lower().rjust(64, "0")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lending", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=180)
    a = ap.parse_args()
    M = {m: r for m, r in json.load(open(a.lending))["markets"].items() if r["mode"] == "block"}
    for m, r in M.items():                     # ставка — первое слово (делегаторы Cream-типа отдают хвост)
        r["rate"] = word(ec(m, "0xf8f9da28")) or 0
        dec = word(ec(r["underlying"], "0x313ce567")) if r.get("underlying") else 18
        r["dec"] = dec if dec is not None else 18
        r["px"] = r["borrows_usd"] / r["borrows"] if r.get("borrows_usd") and r.get("borrows") else None
    eth = word(ec(ETH_USD, "0x50d25bcd")) / 1e8      # Chainlink ETH/USD: Ionic считает ликвидность в ETH
    for r in M.values():
        if r["px"] is None and r.get("underlying") == WETH:
            r["px"] = eth
    head = int(rpc("eth_blockNumber", []), 16)

    borrowers = {}
    h = ec(ION, "0x32abcdbe")
    n = word(h, 1)
    borrowers[ION] = {"0x" + h[2 + 64 * (2 + i) + 24:2 + 64 * (3 + i)] for i in range(n)}
    log(f"Ionic getAllBorrowers: {n}")
    other = [m for m, r in M.items() if r["comptroller"] != ION]
    span, errs, step = a.days * 43200, 0, 5000
    for k, lo in enumerate(range(head - span, head, step)):
        try:
            logs = rpc("eth_getLogs", [{"address": other, "fromBlock": hex(lo), "toBlock": hex(min(lo + step - 1, head)), "topics": [T_BORROW]}])
        except RuntimeError:
            errs += 1
            continue
        for l in logs:
            borrowers.setdefault(M[l["address"].lower()]["comptroller"], set()).add("0x" + l["data"][26:66])
        if k % 100 == 0:
            log(f"Borrow: окно {k}/{span // step}, ошибок {errs}, заёмщиков {sum(len(s) for s in borrowers.values())}")
        time.sleep(0.2)
    log(f"Borrow: ошибок окон {errs}; заёмщиков по comptroller: { {c[:10]: len(s) for c, s in borrowers.items()} }")

    res = []
    for comp, accs in borrowers.items():
        mk = [m for m, r in M.items() if r["comptroller"] == comp]
        for j, acc in enumerate(sorted(accs)):
            debts = {}
            if j % 200 == 0:
                log(f"счета {comp[:10]}: {j}/{len(accs)}")
            liq = ec(comp, "0x5ec88c79" + arg(acc))
            if liq and len(liq) >= 2 + 64 * 4:          # Ionic: (err, залог, запас, дефицит) в ETH
                coll, lq, sh = (word(liq, i) / 1e18 * eth for i in (1, 2, 3))
            else:                                       # Compound v2: (err, запас, дефицит) в USD
                coll, lq, sh = None, (word(liq, 1) or 0) / 1e18, (word(liq, 2) or 0) / 1e18
            if coll == 0 and sh == 0:
                continue
            h = ec(comp, "0xabfceffc" + arg(acc))       # getAssetsIn: займ сам вносит рынок в список счёта
            ins = {"0x" + h[2 + 64 * (2 + i) + 24:2 + 64 * (3 + i)] for i in range(word(h, 1) or 0)} if h else None
            for m in (mk if ins is None else [x for x in mk if x in ins]):
                d = word(ec(m, "0xc37f68e2" + arg(acc)), 2)   # getAccountSnapshot: borrowBalanceStored у Ionic нет (FunctionNotFound)
                if d:
                    r = M[m]
                    debts[m] = (d / 10 ** r["dec"] * r["px"]) if r["px"] else 0.0
            if not debts:
                continue
            debt = sum(debts.values())
            grow = sum(v * M[m]["rate"] * BPY / 1e18 / 365 for m, v in debts.items())   # $/сут сейчас
            x = {"comp": comp, "acc": acc, "debt_usd": debt, "coll": coll, "liq": lq, "short": sh,
                 "grow_day": grow, "debts": {M[m]["symbol"]: round(v, 2) for m, v in debts.items()}}
            x["days_now"] = x["liq"] / grow if grow and x["liq"] else None
            x["days_denim"] = x["days_now"] / 10 if x["days_now"] is not None else None
            res.append(x)
    res.sort(key=lambda x: -x["debt_usd"])
    json.dump(res, open(os.path.join(a.out, "accounts.json"), "w"), indent=1)

    names = {ION: "Ionic"}
    print(f"С5 счета рынков «на блок» — head {head}; Borrow за {a.days} сут (ошибок окон {errs}); бонус ликвидатора 8–10%")
    for comp in borrowers:
        xs = [x for x in res if x["comp"] == comp]
        sh = [x for x in xs if x["short"] > 0]
        near = [x for x in xs if x["days_denim"] is not None and x["days_denim"] <= 30]
        print(f"{names.get(comp, comp[:10])}: счетов с долгом {len(xs)}, долг ${sum(x['debt_usd'] for x in xs):,.0f}; "
              f"уже в дефиците {len(sh)} (долг ${sum(x['debt_usd'] for x in sh):,.0f}, дефицит ${sum(x['short'] for x in sh):,.0f}); "
              f"дойдут до дефицита ≤30 сут после Denim {len(near)} (долг ${sum(x['debt_usd'] for x in near):,.0f})")
    print("\n== счета с долгом ≥ $20 ==")
    for x in res:
        if x["debt_usd"] < 20:
            continue
        dn = f"{x['days_now']:.0f}→{x['days_denim']:.1f} сут" if x["days_now"] is not None else "—"
        print(f"  {names.get(x['comp'], x['comp'][:10]):10} {x['acc']} долг ${x['debt_usd']:,.0f} запас ${x['liq']:,.0f} "
              f"дефицит ${x['short']:,.0f} рост ${x['grow_day']:.2f}/сут до дефицита {dn} {x['debts']}")


if __name__ == "__main__":
    main()
