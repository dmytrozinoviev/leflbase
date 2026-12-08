#!/usr/bin/env python3
"""R1b: селекторы функций из байткода (PUSH4 … EQ в диспетчере) + имена из базы сигнатур openchain.
Эксплорер Robinhood (Blockscout) закрыт Cloudflare — исходники не достать, читаем интерфейс по коду."""
import json, sys, time, urllib.request
RPC = "https://rpc.mainnet.chain.robinhood.com"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}

def code(a):
    b = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getCode", "params": [a, "latest"]}).encode()
    time.sleep(1.2)
    return bytes.fromhex(json.loads(urllib.request.urlopen(urllib.request.Request(RPC, b, UA), timeout=30).read())["result"][2:])

def selectors(c):
    out, i = [], 0
    while i < len(c):
        op = c[i]
        if op == 0x63 and i + 5 < len(c):               # PUSH4 x; затем EQ (0x14) рядом — диспетчер
            s = c[i + 1:i + 5].hex()
            if 0x14 in c[i + 5:i + 8] and s not in out:
                out.append(s)
        i += 1 + (op - 0x5f if 0x60 <= op <= 0x7f else 0)
    return out

def names(sels):
    q = ",".join("0x" + s for s in sels)
    try:
        d = json.loads(urllib.request.urlopen(urllib.request.Request(
            "https://api.openchain.xyz/signature-database/v1/lookup?filter=true&function=" + q, headers={"User-Agent": "Mozilla/5.0"}), timeout=30).read())
        return {k[2:]: [x["name"] for x in (v or [])] for k, v in d["result"]["function"].items()}
    except Exception as e:                              # noqa: BLE001
        return {"_err": str(e)}

def main():
    res = {}
    for a in sys.argv[1:]:
        c = code(a); s = selectors(c); n = names(s)
        res[a] = {"size": len(c), "selectors": {x: n.get(x, []) for x in s}}
        print(f"\n== {a} ({len(c)} байт), селекторов {len(s)}")
        for x in s:
            print(f"  {x}  {', '.join(n.get(x, [])[:3]) or '?'}")
        for k in ("_err",):
            if k in n: print("  ", n[k])
    json.dump(res, open("r1b_selectors.json", "w"), indent=1)


if __name__ == "__main__":
    main()
