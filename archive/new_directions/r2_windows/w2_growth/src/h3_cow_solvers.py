"""H3: CoW-сольвинг на Base/Arbitrum — кто из солверов выигрывает и есть ли новые.

Считает события GPv2Settlement `Settlement(address indexed solver)` (одна на settle) и `Trade` по сутки-срезам
раз в N дней за последние ~180 дней: доля каждого солвера по settle и по сделкам, первая встреча в срезах.
Без цен: размер котла берётся из DefiLlama (выручка CoW по сети), здесь — только как он делится.

    python3 h3_cow_solvers.py [base|arbitrum] [шаг_дней=15] [срезов=13]
"""
import json
import sys
import time
import collections
import urllib.request

SETTLEMENT = "0x9008D19f58AAbD9eD0D60971565AA8510560ab41"
T_SETTLEMENT = "0x40338ce1a7c49204f0099533b1e9a7ee0a3d261f84974ab7af36105b8c4e9db4"
T_TRADE = "0xa07a543ab8a018198e99ca0184c93fe9050a79400a0a723441f84de1d972cc17"

CHAINS = {
    # бесплатный архив логов: publicnode/drpc на −90 дн отказывают (29.10), Tenderly — ≤ 1000 блоков за вызов
    "base": {"rpc": "https://gateway.tenderly.co/public/base", "chunk": 1000},
    "arbitrum": {"rpc": "https://arb1.arbitrum.io/rpc", "chunk": 20000},
    "mainnet": {"rpc": "https://ethereum-rpc.publicnode.com", "chunk": 5000},
}


def rpc(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, body, {"content-type": "application/json", "user-agent": "radar"})
            r = json.load(urllib.request.urlopen(req, timeout=60))
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
        except Exception as e:  # noqa: BLE001 — сбой RPC ≠ пустой ответ: повтор, потом падаем
            if attempt == 4:
                raise
            time.sleep(2 + attempt * 3)


def block_ts(url, n):
    return int(rpc(url, "eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)


def logs(url, frm, to, chunk):
    out = []
    a = frm
    while a <= to:
        b = min(a + chunk - 1, to)
        try:
            out += rpc(url, "eth_getLogs", [{"address": SETTLEMENT, "fromBlock": hex(a), "toBlock": hex(b),
                                              "topics": [[T_SETTLEMENT, T_TRADE]]}])
            a = b + 1
        except Exception:
            if chunk <= 250:
                raise
            chunk //= 2
    return out


def day_slice(c, head, days_back, per_day):
    to = head - int(days_back * per_day)
    frm = to - per_day + 1
    lg = logs(c["rpc"], frm, to, c["chunk"])
    settles = collections.Counter()
    trades_by_tx = collections.Counter()
    solver_by_tx = {}
    for l in lg:
        if l["topics"][0] == T_SETTLEMENT:
            s = "0x" + l["topics"][1][-40:]
            settles[s] += 1
            solver_by_tx[l["transactionHash"]] = s
        else:
            trades_by_tx[l["transactionHash"]] += 1
    trades = collections.Counter()
    for tx, n in trades_by_tx.items():
        trades[solver_by_tx.get(tx, "?")] += n
    return {"from": frm, "to": to, "ts": block_ts(c["rpc"], to), "settles": settles, "trades": trades}


def main():
    chain = sys.argv[1] if len(sys.argv) > 1 else "base"
    step = int(sys.argv[2]) if len(sys.argv) > 2 else 15
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 13
    c = CHAINS[chain]
    head = int(rpc(c["rpc"], "eth_blockNumber", []), 16)
    probe = 200000
    per_day = int(86400 * probe / (block_ts(c["rpc"], head) - block_ts(c["rpc"], head - probe)))
    print(f"{chain}: блоков в сутках ≈ {per_day}", flush=True)
    slices = []
    for i in range(n):
        s = day_slice(c, head, i * step, per_day)
        slices.append(s)
        tot_s, tot_t = sum(s["settles"].values()), sum(s["trades"].values())
        top = ", ".join(f"{a[:10]}…{100 * v / tot_t:.0f}%" for a, v in s["trades"].most_common(5)) if tot_t else ""
        print(f"{chain} −{i * step:>3} дн {time.strftime('%Y-%m-%d', time.gmtime(s['ts']))}: settle {tot_s}, "
              f"сделок {tot_t}, солверов {len(s['settles'])} | топ по сделкам: {top}", flush=True)
    # первая встреча солвера в срезах (от старых к новым)
    first = {}
    for i in reversed(range(n)):
        for a in slices[i]["settles"]:
            first.setdefault(a, i * step)
    last = slices[0]
    tot_t = sum(last["trades"].values()) or 1
    tot_s = sum(last["settles"].values()) or 1
    print(f"\n{chain}: последние сутки — солвер, settle, доля settle, доля сделок, впервые в срезах (дн назад)")
    for a, v in last["settles"].most_common():
        print(f"  {a} {v:>5} {100 * v / tot_s:5.1f}% {100 * last['trades'][a] / tot_t:5.1f}%  ≥{first[a]}")
    new = [a for a, d in first.items() if d <= 90 and d < (n - 1) * step]
    print(f"\nвпервые в срезах ≤ 90 дн назад: {len(new)}")
    for a in new:
        share = [100 * s["trades"][a] / (sum(s["trades"].values()) or 1) for s in slices]
        print(f"  {a} впервые −{first[a]} дн; доля сделок по срезам (новые→старые): "
              + " ".join(f"{x:.0f}" for x in share))
    json.dump({"chain": chain, "step": step, "slices": [
        {"ts": s["ts"], "settles": dict(s["settles"]), "trades": dict(s["trades"])} for s in slices]},
        open(f"h3_{chain}.json", "w"))


if __name__ == "__main__":
    main()
