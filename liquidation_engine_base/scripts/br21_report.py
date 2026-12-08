#!/usr/bin/env python3
"""Разбор BR21 (stdlib): probe.jsonl + frames.txt в одном каталоге → отчёт.

A. Мемпул: какие провайдеры дали ожидающие tx, какая доля tx кадров пришла от них РАНЬШЕ кадра, видели ли
   transmit/метакол заранее и на сколько мс.
B. Флешблоки: каждая ликвидация окна (Morpho / Moonwell / Aave) — номер её кадра против кадра transmit того же
   блока, позиция в кадре, чаевые. Логи и tx — бесплатный Tenderly gateway.
"""
import json
import os
import statistics
import sys
import urllib.request

RPC = "https://base.gateway.tenderly.co"
TOPICS = {
    "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41": "morpho",
    "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52": "moonwell",
    "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286": "aave",
}
ANSWER = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"


def rpc(m, p):
    req = urllib.request.Request(RPC, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.loads(r.read())
    if "error" in j:
        raise RuntimeError(str(j["error"])[:200])
    return j["result"]


def main(path):
    d = os.path.dirname(os.path.abspath(path))
    rows = [json.loads(x) for x in open(path) if x.strip()]
    eps = {}
    for r in rows:
        if r["kind"] == "ep":
            eps.setdefault(r["p"], r)
    stat = next((r["stat"] for r in reversed(rows) if r["kind"] in ("end", "stat")), {})
    trig = [r for r in rows if r["kind"] == "trig"]
    print("=== A. Мемпул (ожидающие tx) по провайдерам")
    print(f"{'провайдер':22} {'режим':5} {'ok':3} {'сообщ.':>8} {'tx кадров раньше':>18} {'trig раньше':>12} lead p50 мс")
    for p in sorted(set(eps) | set(stat)):
        e = eps.get(p, {})
        s = stat.get(p, {})
        tot = s.get("frame_tx_total", 0)
        sb = s.get("frame_tx_seen_before", 0)
        leads = [t["leads"][p] for t in trig if p in t.get("leads", {})]
        cov = f"{sb}/{tot} ({100.0 * sb / tot:.1f}%)" if tot else "-"
        lp = f"{statistics.median(leads):.0f}" if leads else "-"
        err = "" if e.get("ok") else ("  " + e.get("err", "нет ответа")[:90])
        print(f"{p:22} {e.get('mode', '?'):5} {'да' if e.get('ok') else 'нет':3} {s.get('msgs', 0):>8} {cov:>18} "
              f"{len(leads):>5}/{len(trig):<6} {lp}{err}")

    # B
    fpath = os.path.join(d, "frames.txt")
    if not os.path.exists(fpath):
        print("frames.txt нет")
        return
    blks = []
    with open(fpath) as f:
        for line in f:
            b = line.split(" ", 1)[0]
            if b.isdigit() and int(b) > 0:
                blks.append(int(b))
    if not blks:
        print("кадров нет")
        return
    b0, b1 = min(blks), min(max(blks), int(rpc("eth_blockNumber", []), 16) - 2)
    print(f"\n=== B. Флешблоки: блоки {b0}–{b1} ({b1 - b0 + 1}), ликвидации окна")
    liqs = []
    step = 2000
    for s0 in range(b0, b1 + 1, step):
        try:
            logs = rpc("eth_getLogs", [{"fromBlock": hex(s0), "toBlock": hex(min(b1, s0 + step - 1)),
                                        "topics": [list(TOPICS)]}])
        except Exception as e:
            print(f"  getLogs {s0}: {e}")
            continue
        for lg in logs:
            liqs.append((int(lg["blockNumber"], 16), int(lg["transactionIndex"], 16), lg["transactionHash"].lower(),
                         TOPICS[lg["topics"][0]]))
    liqs = sorted(set(liqs))
    print(f"  ликвидаций (логов): {len(liqs)}, tx: {len({x[2] for x in liqs})}")
    if not liqs:
        return
    want = {}
    lblk = sorted({x[0] for x in liqs})
    ans = {}
    for b in lblk:
        try:
            for lg in rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b), "topics": [[ANSWER]]}]):
                ans.setdefault(b, []).append((int(lg["transactionIndex"], 16), lg["transactionHash"].lower(),
                                              lg["address"].lower()))
        except Exception as e:
            print(f"  answer {b}: {e}")
    for _, _, h, _ in liqs:
        want[h[2:18]] = h
    for b, lst in ans.items():
        for _, h, _ in lst:
            want[h[2:18]] = h
    where = {}                                   # хэш → (блок, кадр, позиция, t приёма)
    with open(fpath) as f:
        for line in f:
            parts = line.split()
            if len(parts) < 4:
                continue
            b, idx, t = int(parts[0]), int(parts[1]), float(parts[2])
            if b not in ans and b not in set(lblk):
                continue
            for pos, pre in enumerate(parts[3:]):
                if pre in want:
                    where[want[pre]] = (b, idx, pos, t)
    print(f"  {'блок':>9} {'idx':>5} {'кадр':>4} {'поз':>4} {'tip gwei':>9} {'протокол':8} to         | transmit "
          f"того же блока до ликвидации: idx/кадр/поз  Δкадр")
    dist = {}
    seen_tx = set()
    for b, ti, h, proto in liqs:
        if h in seen_tx:
            continue
        seen_tx.add(h)
        try:
            tx = rpc("eth_getTransactionByHash", [h])
            blk = rpc("eth_getBlockByNumber", [hex(b), False])
            base = int(blk["baseFeePerGas"], 16)
            tip = min(int(tx.get("maxPriorityFeePerGas", tx["gasPrice"]), 16),
                      int(tx.get("maxFeePerGas", tx["gasPrice"]), 16) - base) / 1e9
            to = (tx.get("to") or "")[:10]
        except Exception:
            tip, to = float("nan"), "?"
        w = where.get(h)
        prev = [a for a in ans.get(b, []) if a[0] < ti]
        tr = max(prev) if prev else None
        trs = "-"
        dk = None
        if tr:
            wt = where.get(tr[1])
            if wt and w:
                dk = w[1] - wt[1]
                trs = f"{tr[0]}/{wt[1]}/{wt[2]}  {dk:+d}"
            else:
                trs = f"{tr[0]}/?"
        if dk is not None:
            dist[dk] = dist.get(dk, 0) + 1
        ws = f"{w[1]:>4} {w[2]:>4}" if w else "   ?    ?"
        print(f"  {b:>9} {ti:>5} {ws} {tip:>9.4f} {proto:8} {to} | {trs}")
    print(f"\n  Δкадр (кадр ликвидации − кадр transmit): {dict(sorted(dist.items()))}")
    print("  0 = в одном флешблоке с transmit (нужен мемпул); 1 = голова следующего (реакция на кадр + чаевые)")


if __name__ == "__main__":
    main(sys.argv[1])
