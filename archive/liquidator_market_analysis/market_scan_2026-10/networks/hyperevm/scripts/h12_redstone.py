#!/usr/bin/env python3
"""H12 — RedStone pull на HyperEVM: может ли пушить любой и насколько цена вне цепи раньше пуша (README §11).

Только stdlib (гоняется на временном инстансе в Токио). Адаптеры 0xe4ae8874 / 0x24c89643: пуш = вызов 0xb7a16251
с подписанным пакетом RedStone в хвосте calldata (маркер 0x000002ed57011e0000), порог 3 подписанта.

  A. Пуши за последние --blocks: время пакета из calldata (парсер формата RedStone с конца) → задержка
     «пакет → блок» = ts блока − ts пакета; релейеры (tx.to = адаптер) против ботов (пуш внутри своей tx).
  B. Открыт ли пуш: eth_call последнего пуша релейера от постороннего адреса на блоке перед ним (и на latest).
  C. Гейтвей RedStone из этого хоста --poll секунд: RTT, возраст пакета HYPE в момент первого получения, шаг
     обновления пакетов; параллельно ловим пуши в цепи и считаем фору = ts блока пуша − момент, когда мы
     впервые увидели этот же пакет.

    python3 h12_redstone.py --rpc https://hyperevm.rpc.sentio.xyz --blocks 86400 --poll 900 --out h12.json
"""
import argparse
import json
import statistics as st
import threading
import time
import urllib.request

ADAPTERS = ["0xe4ae88743c3834d0c492eabc47384c84bcadc6a6", "0x24c8964338deb5204b096039147b8e8c3aea42cc"]
MARKER = "000002ed57011e0000"
GATEWAYS = ["https://oracle-gateway-1.a.redstone.finance", "https://oracle-gateway-2.a.redstone.finance"]
FEED = "HYPE"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}


def rpc(url, m, p, timeout=30):
    for i in range(5):
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
            r = json.loads(urllib.request.urlopen(urllib.request.Request(url, body, UA), timeout=timeout).read())
            if "error" in r:
                if "revert" in str(r["error"]).lower() or r["error"].get("code") == 3:
                    return {"revert": r["error"]}
                raise RuntimeError(str(r["error"])[:120])
            return r["result"]
        except RuntimeError:
            raise
        except Exception:                               # noqa: BLE001
            time.sleep(1 + i)
    raise RuntimeError(f"{m}: сбой узла")


def pkg_timestamps(inp):
    """Метки времени (мс) пакетов RedStone в calldata; разбор с конца по маркеру."""
    h = inp[2:] if inp.startswith("0x") else inp
    i = h.rfind(MARKER)
    if i < 0:
        return []
    b = bytes.fromhex(h[:i] if len(h[:i]) % 2 == 0 else h[:i - 1])
    p = len(b)
    try:
        msz = int.from_bytes(b[p - 3:p], "big")       # хвост: … пакеты | число пакетов (2) | метаданные | размер (3) | маркер
        p = p - 3 - msz
        cnt = int.from_bytes(b[p - 2:p], "big")
        p -= 2
        ts = []
        for _ in range(cnt):
            p -= 65
            npts = int.from_bytes(b[p - 3:p], "big"); p -= 3
            vsz = int.from_bytes(b[p - 4:p], "big"); p -= 4
            ts.append(int.from_bytes(b[p - 6:p], "big")); p -= 6
            p -= npts * (32 + vsz)
            if p < 0:
                break
        return ts
    except Exception:                                   # noqa: BLE001
        return []


def pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://hyperevm.rpc.sentio.xyz")
    ap.add_argument("--blocks", type=int, default=86400)
    ap.add_argument("--win", type=int, default=9999)
    ap.add_argument("--poll", type=int, default=900)
    ap.add_argument("--every", type=float, default=1.5)
    ap.add_argument("--out", required=True)
    ap.add_argument("--selfpush", default="", help="файл «tx блок сегмент» — самопуши ликвидаций из H10")
    a = ap.parse_args()
    R = a.rpc
    res = {"generated": time.strftime("%F %T UTC", time.gmtime())}
    bts = {}

    def block_ts(n):
        if n not in bts:
            bts[n] = int(rpc(R, "eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)
        return bts[n]

    def push_info(txh, n):
        t = rpc(R, "eth_getTransactionByHash", [txh])
        ts = pkg_timestamps(t["input"])
        bt = block_ts(n)
        to = (t.get("to") or "").lower()
        return {"tx": txh, "block": n, "block_ts": bt, "from": t["from"].lower(), "to": to,
                "kind": "relayer" if to in ADAPTERS else "bot", "pkg_ts_ms": ts,
                "lead_s": (bt - max(ts) / 1000) if ts else None}

    # A
    hd = int(rpc(R, "eth_blockNumber", []), 16)
    txs = {}
    for b in range(hd - a.blocks, hd + 1, a.win + 1):
        for x in rpc(R, "eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hd, b + a.win)), "address": ADAPTERS}]):
            txs[x["transactionHash"]] = int(x["blockNumber"], 16)
    pushes = []
    for i, (h, n) in enumerate(sorted(txs.items(), key=lambda kv: kv[1])):
        try:
            pushes.append(push_info(h, n))
        except Exception as e:                          # noqa: BLE001
            pushes.append({"tx": h, "error": str(e)[:80]})
    res["pushes"] = pushes
    hist = []
    if a.selfpush:
        for ln in open(a.selfpush):
            h, n, seg = ln.split()
            try:
                x = push_info(h, int(n))
                x["segment"] = seg
                hist.append(x)
            except Exception:                           # noqa: BLE001
                pass
    res["selfpush_hist"] = hist

    # B
    rel = [p for p in pushes if p.get("kind") == "relayer" and p.get("pkg_ts_ms")]
    perm = {}
    if rel:
        p = rel[-1]
        t = rpc(R, "eth_getTransactionByHash", [p["tx"]])
        for lab, frm, blk in (("посторонний, блок перед пушем", "0x000000000000000000000000000000000000dEaD", hex(p["block"] - 1)),
                              ("сам релейер, блок перед пушем", p["from"], hex(p["block"] - 1)),
                              ("посторонний, latest", "0x000000000000000000000000000000000000dEaD", "latest")):
            r = rpc(R, "eth_call", [{"from": frm, "to": t["to"], "data": t["input"], "gas": hex(3_000_000)}, blk])
            perm[lab] = "ok" if isinstance(r, str) else r.get("revert")
        perm["tx"] = p["tx"]
    res["permissionless"] = perm

    # C
    seen = {}                                           # ts пакета HYPE (мс) → когда впервые увидели (с)
    gw = {"rtt_ms": [], "age_first_s": [], "errors": 0, "url": None}
    chain_push = []
    stop = time.time() + a.poll

    def watch_chain():
        last = int(rpc(R, "eth_blockNumber", []), 16)
        while time.time() < stop:
            time.sleep(2)
            try:
                cur = int(rpc(R, "eth_blockNumber", []), 16)
                if cur <= last:
                    continue
                for x in rpc(R, "eth_getLogs", [{"fromBlock": hex(last + 1), "toBlock": hex(cur), "address": ADAPTERS}]):
                    if not any(c["tx"] == x["transactionHash"] for c in chain_push):
                        chain_push.append(push_info(x["transactionHash"], int(x["blockNumber"], 16)))
                last = cur
            except Exception:                           # noqa: BLE001
                pass
    th = threading.Thread(target=watch_chain, daemon=True)
    th.start()
    gi = 0
    while time.time() < stop:
        url = f"{GATEWAYS[gi % 2]}/data-packages/latest/redstone-primary-prod"
        gi += 1
        t0 = time.time()
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15).read())
            t1 = time.time()
            gw["rtt_ms"].append((t1 - t0) * 1000)
            for pk in d.get(FEED, []):
                ts = pk["timestampMilliseconds"]
                if ts not in seen:
                    seen[ts] = t1
                    gw["age_first_s"].append(t1 - ts / 1000)
        except Exception:                               # noqa: BLE001
            gw["errors"] += 1
        time.sleep(max(0, a.every - (time.time() - t0)))
    th.join(timeout=10)
    steps = sorted(seen)
    gw["pkg_step_s"] = [(b2 - b1) / 1000 for b1, b2 in zip(steps, steps[1:])]
    lead_vs_us = []
    for c in chain_push:
        for ts in c.get("pkg_ts_ms") or []:
            if ts in seen:
                lead_vs_us.append(c["block_ts"] - seen[ts])
    res["gateway"] = {k: v for k, v in gw.items()}
    res["chain_push_during_poll"] = chain_push
    res["advantage_s"] = lead_vs_us
    json.dump(res, open(a.out, "w"))

    print(f"H12 RedStone на HyperEVM, {res['generated']}; пушей за {a.blocks} блоков: {len(pushes)}")
    for k in ("relayer", "bot"):
        P = [p for p in pushes if p.get("kind") == k and p.get("lead_s") is not None]
        if P:
            L = [p["lead_s"] for p in P]
            fr = {}
            for p in P:
                fr[p["from"][:10]] = fr.get(p["from"][:10], 0) + 1
            print(f"  {k}: пушей {len(P)}, задержка «пакет → блок» p10 {pct(L, .1):.1f} с, p50 {pct(L, .5):.1f} с, "
                  f"p90 {pct(L, .9):.1f} с; отправители {sorted(fr.items(), key=lambda kv: -kv[1])[:6]}")
    for seg in ("open", "atlas", "oracle_in_tx"):
        L = [x["lead_s"] for x in hist if x.get("segment") == seg and x.get("lead_s") is not None]
        if L:
            print(f"  самопуш в ликвидации (история H10, {seg}): {len(L)}, задержка «пакет → блок» p10 {pct(L, .1):.1f} p50 {pct(L, .5):.1f} p90 {pct(L, .9):.1f} с")
    print(f"  без разобранного пакета: {sum(1 for p in pushes if p.get('lead_s') is None)}")
    print(f"Открыт ли пуш (eth_call чужого пуша): {perm}")
    print(f"Гейтвей ({a.poll} с, раз в {a.every} с): RTT p50 {pct(gw['rtt_ms'], .5) or 0:.0f} мс p90 {pct(gw['rtt_ms'], .9) or 0:.0f} мс, "
          f"ошибок {gw['errors']}; новых пакетов {FEED} {len(seen)}, шаг p50 {pct(gw['pkg_step_s'], .5)} с; "
          f"возраст пакета при первом получении p10 {pct(gw['age_first_s'], .1) or 0:.1f} p50 {pct(gw['age_first_s'], .5) or 0:.1f} p90 {pct(gw['age_first_s'], .9) or 0:.1f} с")
    print(f"Пушей в цепи за время опроса {len(chain_push)}; фора «мы увидели пакет → он в блоке»: "
          f"{[round(x, 1) for x in sorted(lead_vs_us)]}")


if __name__ == "__main__":
    main()
