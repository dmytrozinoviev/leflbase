#!/usr/bin/env python3
"""R2 W1 С7 (04.11) — «стоящие» tx против реакции: кто берёт не-Atlas ликвидации Morpho Base и как.

Вопрос: после Denim реакция на блок N садится не раньше N+2. Встать в сам блок события можно только tx, отправленной
заранее, с tip НИЖЕ события (порядок в блоке — по tip). Делают ли так победители уже сейчас (флешблоки — те же 200 мс)?

Окно — вся запись С6 (флешблоки с 31.10). Для каждого разлока Atlas (SecondaryRoundIdUpdated) и transmit OCR2
(cbETH/AERO AnswerUpdated) и каждой ликвидации Morpho Blue:
  • metacall: блок, idx, флешблок, effective tip;
  • ликвидация: Atlas (в tx разлока / to = EntryPoint) или нет; для не-Atlas — от события: Δблоков, Δфлешблоков,
    Δidx, tip, отправитель; класс: «тот же флешблок» (реакцией невозможно) / k+1 / k+2+ / другой блок;
  • отправители не-Atlas: tx за окно (nonce на концах окна) против числа ликвидаций — «стоящие/спам» или реакция.
Без ключей: RPC бесключевые (tenderly → drpc → mainnet.base.org). Вывод — report.txt + rows.json в --out.

    python c7_standing.py --fb ~/research/data/w1_c6/fb --out @DIR@
"""
import argparse
import glob
import gzip
import json
import os
import sys
import time
import urllib.request
from collections import Counter, defaultdict

RPCS = ["https://base.gateway.tenderly.co", "https://base.drpc.org", "https://mainnet.base.org"]
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
T_SEC = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
T_ANS = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
AGGS = {"0x05c84a58fe042275b37db038baacd15f410c7bb0": "WETH", "0x243d5582c12c905c939f97e66f8ee0cdec80ce02": "cbDOGE",
        "0x43151d66d653ad888bf909f006a01792d5f33243": "JitoSOL", "0x4b6f092e0e13b94ffaf2c59aabdeb85a5342e9c1": "AAVE",
        "0x540e67a10128a32bd7dee10067fd6e9c528201d3": "cbADA", "0x57b823541ab83ecdcd0b25a23d8fd572764d4ad9": "SOL",
        "0x71e021bc2e8a709b72ac7b6036e5b2bf30f263d0": "cbETH", "0xaa768940e12b59b37ec6a334d343bd0dc43aabd1": "cbHYPE",
        "0xb00e68fb3754ee8cc7b5f61348a2f09d53fb2e0e": "cbZEC", "0xd175aa4ed3aeccd03266c2bbbb16b0b419d005aa": "cbLTC",
        "0xe5ec87a39445b8d5b751b116802a53c5ae7e9df1": "cbBTC", "0xfa9ebd1fc381c5babb495bb53664ae9b6665e4e4": "cbXRP",
        "0xfcddfb2294beba43987516371febb2e677eb403e": "AERO"}
OCR2 = {a for a, s in AGGS.items() if s in ("cbETH", "AERO")}
LOOK = 30          # блоков после события, в которых ищем ликвидации (≈60 с)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def rpc(method, params, batch=None):
    body = batch if batch is not None else {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    err = None
    for attempt in range(6):
        for u in RPCS:
            try:
                req = urllib.request.Request(u, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "User-Agent": "radar-research"})
                r = json.load(urllib.request.urlopen(req, timeout=30))
                if batch is not None:
                    if isinstance(r, list) and all("result" in x for x in r):
                        return sorted(r, key=lambda x: x["id"])
                    err = str(r)[:200]
                    continue
                if "result" in r:
                    return r["result"]
                err = str(r.get("error"))[:200]
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
        time.sleep(1 + attempt)
    raise RuntimeError(f"{method}: {err}")


def get_logs(frm, to, address, topics, step=2000):
    out = []
    a = frm
    while a <= to:
        b = min(to, a + step - 1)
        try:
            out += rpc("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "address": address, "topics": topics}])
            a = b + 1
        except RuntimeError as e:
            if "429" in str(e) or "Too Many" in str(e):
                log("getLogs 429 — пауза 10 с", a)       # лимит узла, не диапазон: ждём, шаг не трогаем
                time.sleep(10)
                continue
            if step <= 100:
                raise
            step //= 2
            log("getLogs shrink", step, str(e)[:80])
    log(f"getLogs {address if isinstance(address, str) else len(address)} {topics[0][:10]}: {len(out)}")
    return out


def load_frames(fb_dir):
    """блок → [число tx в кадре 0, 1, …] (кадры подряд); время приёма кадра."""
    frames = defaultdict(dict)
    files = sorted(glob.glob(f"{fb_dir}/fb_*.jsonl.gz")) + sorted(glob.glob(f"{fb_dir}/fb_*.jsonl"))
    for fn in files:
        op = gzip.open if fn.endswith(".gz") else open
        with op(fn, "rt") as f:
            for line in f:
                try:
                    blk, idx, ntx, _gas, ms, _p = json.loads(line)
                except Exception:
                    continue
                frames[blk][idx] = (ntx, ms)
    out = {}
    for blk, d in frames.items():
        if 0 not in d or sorted(d) != list(range(len(d))):
            continue
        out[blk] = [d[i] for i in range(len(d))]
    return out


def fb_of(frames, blk, txi):
    fr = frames.get(blk)
    if not fr:
        return None
    acc = 0
    for k, (ntx, _ms) in enumerate(fr):
        acc += ntx
        if txi < acc:
            return k
    return None


def txs(hashes):
    out = {}
    hs = list(hashes)
    for i in range(0, len(hs), 20):
        chunk = hs[i:i + 20]
        r = rpc(None, None, batch=[{"jsonrpc": "2.0", "id": j, "method": "eth_getTransactionByHash", "params": [h]}
                                    for j, h in enumerate(chunk)])
        q = rpc(None, None, batch=[{"jsonrpc": "2.0", "id": j, "method": "eth_getTransactionReceipt", "params": [h]}
                                    for j, h in enumerate(chunk)])
        for h, t, rc in zip(chunk, r, q):
            t, rc = t["result"], rc["result"]
            out[h] = {"from": t["from"].lower(), "to": (t.get("to") or "").lower(),
                      "tip": int(t.get("maxPriorityFeePerGas") or t.get("gasPrice") or "0x0", 16),
                      "egp": int(rc.get("effectiveGasPrice") or "0x0", 16), "gas": int(rc["gasUsed"], 16),
                      "idx": int(rc["transactionIndex"], 16), "blk": int(rc["blockNumber"], 16),
                      "status": int(rc.get("status") or "0x1", 16)}
        time.sleep(0.1)
    return out


def basefees(blocks):
    out = {}
    bs = sorted(blocks)
    for i in range(0, len(bs), 20):
        chunk = bs[i:i + 20]
        r = rpc(None, None, batch=[{"jsonrpc": "2.0", "id": j, "method": "eth_getBlockByNumber", "params": [hex(b), False]}
                                    for j, b in enumerate(chunk)])
        for b, x in zip(chunk, r):
            out[b] = int(x["result"].get("baseFeePerGas") or "0x0", 16)
        time.sleep(0.1)
    return out


def q(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p))] if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fb", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    frames = load_frames(a.fb)
    b0, b1 = min(frames), max(frames)
    log(f"кадров: блоков {len(frames)} полных, окно {b0}..{b1} ({(b1 - b0) * 2 / 3600:.1f} ч)")

    unl = get_logs(b0, b1, list(AGGS), [T_SEC])
    ans = get_logs(b0, b1, list(OCR2), [T_ANS])
    liq = get_logs(b0, b1 + LOOK, MORPHO, [T_LIQ])
    log(f"разлоков {len(unl)}, transmit OCR2 {len(ans)}, ликвидаций Morpho {len(liq)}")

    need = {l["transactionHash"] for l in unl + ans + liq}
    T = txs(need)
    BF = basefees({t["blk"] for t in T.values()})
    for t in T.values():
        t["eff_tip"] = max(0, t["egp"] - BF.get(t["blk"], 0))

    events = []
    for l in unl:
        h = l["transactionHash"]
        events.append({"kind": "unlock", "asset": AGGS.get(l["address"].lower(), "?"), "tx": h, "blk": T[h]["blk"],
                       "idx": T[h]["idx"], "fb": fb_of(frames, T[h]["blk"], T[h]["idx"]), "tip": T[h]["eff_tip"],
                       "atlas": T[h]["to"] == ATLAS})
    for l in ans:
        h = l["transactionHash"]
        events.append({"kind": "transmit", "asset": AGGS.get(l["address"].lower(), "?"), "tx": h, "blk": T[h]["blk"],
                       "idx": T[h]["idx"], "fb": fb_of(frames, T[h]["blk"], T[h]["idx"]), "tip": T[h]["eff_tip"],
                       "atlas": False})
    events.sort(key=lambda e: (e["blk"], e["idx"]))
    unlock_tx = {e["tx"] for e in events if e["kind"] == "unlock"}

    rows = []
    for l in liq:
        h = l["transactionHash"]
        t = T[h]
        blk, idx = t["blk"], t["idx"]
        atlas = h in unlock_tx or t["to"] == ATLAS
        # ближайшее событие не позже ликвидации в окне LOOK блоков
        prev = [e for e in events if (e["blk"] < blk or (e["blk"] == blk and e["idx"] < idx)) and blk - e["blk"] <= LOOK]
        ev = prev[-1] if prev else None
        fb = fb_of(frames, blk, idx)
        r = {"tx": h, "blk": blk, "idx": idx, "fb": fb, "from": t["from"], "to": t["to"], "tip": t["eff_tip"],
             "atlas": atlas, "caller": "0x" + l["topics"][2][-40:]}
        if ev:
            r.update(ev_kind=ev["kind"], ev_asset=ev["asset"], ev_blk=ev["blk"], ev_idx=ev["idx"], ev_fb=ev["fb"],
                     ev_tip=ev["tip"], dblk=blk - ev["blk"])
            if r["dblk"] == 0 and fb is not None and ev["fb"] is not None:
                r["dfb"] = fb - ev["fb"]
        rows.append(r)

    # отправители не-Atlas: tx за окно (nonce на концах)
    senders = Counter(r["from"] for r in rows if not r["atlas"])
    nonce = {}
    for s in senders:
        try:
            n0 = int(rpc("eth_getTransactionCount", [s, hex(b0)]), 16)
            n1 = int(rpc("eth_getTransactionCount", [s, hex(b1)]), 16)
            nonce[s] = n1 - n0
        except Exception as e:
            nonce[s] = None
            log("nonce", s, str(e)[:80])

    json.dump({"events": events, "rows": rows, "nonce": nonce, "b0": b0, "b1": b1},
              open(f"{a.out}/rows.json", "w"))

    # ── отчёт ──
    hrs = (b1 - b0) * 2 / 3600
    L = [f"С7 «стоящие против реакции»: окно {b0}..{b1} ({hrs:.1f} ч), полных блоков в записи С6 {len(frames)}",
         f"разлоков Atlas {sum(e['kind'] == 'unlock' for e in events)} (to=EntryPoint {sum(e['atlas'] for e in events)}), "
         f"transmit OCR2 {sum(e['kind'] == 'transmit' for e in events)}, ликвидаций Morpho {len(rows)} "
         f"(Atlas {sum(r['atlas'] for r in rows)}, не-Atlas {sum(not r['atlas'] for r in rows)})", ""]
    ut = [e["tip"] / 1e9 for e in events if e["kind"] == "unlock"]
    tt = [e["tip"] / 1e9 for e in events if e["kind"] == "transmit"]
    L.append(f"tip разлока (metacall), gwei: p10={q(ut, .1)} p50={q(ut, .5)} p90={q(ut, .9)} min={min(ut) if ut else None}")
    L.append(f"tip transmit OCR2, gwei: p10={q(tt, .1)} p50={q(tt, .5)} p90={q(tt, .9)} min={min(tt) if tt else None}")
    ui = [e["idx"] for e in events if e["kind"] == "unlock"]
    uf = [e["fb"] for e in events if e["kind"] == "unlock" and e["fb"] is not None]
    L.append(f"место metacall в блоке: idx p50={q(ui, .5)} · флешблок p50={q(uf, .5)} (из ≈10)")
    L.append("")
    na = [r for r in rows if not r["atlas"]]
    cls = Counter()
    for r in na:
        if "ev_kind" not in r:
            c = "без события ≤30 бл."
        elif r["dblk"] == 0:
            c = f"{r['ev_kind']}: тот же блок, " + (
                "фб ?" if "dfb" not in r else ("ТОТ ЖЕ флешблок" if r["dfb"] == 0 else ("k+1" if r["dfb"] == 1 else "k+2+")))
        else:
            c = f"{r['ev_kind']}: +{min(r['dblk'], 3)}{'+' if r['dblk'] >= 3 else ''} бл."
        r["cls"] = c
        cls[c] += 1
    L.append("не-Atlas ликвидации по отношению к событию:")
    for c, n in cls.most_common():
        tips = [r["tip"] / 1e9 for r in na if r["cls"] == c]
        below = sum(1 for r in na if r["cls"] == c and r.get("ev_tip") is not None and r["tip"] < r["ev_tip"])
        L.append(f"  {c:<38} {n:>4}  tip p50={q(tips, .5)} · tip ниже события {below}/{n}")
    L.append("")
    L.append("отправители не-Atlas: ликвидаций / tx за окно (nonce) / tx в сутки — «стоящие» если tx ≫ ликвидаций")
    by = defaultdict(list)
    for r in na:
        by[r["from"]].append(r)
    for s, rs in sorted(by.items(), key=lambda kv: -len(kv[1]))[:25]:
        n = nonce.get(s)
        c = Counter(r["cls"] for r in rs).most_common(2)
        L.append(f"  {s[:10]} to={rs[0]['to'][:10]} ликв={len(rs):>3} tx={n if n is not None else '?':>6} "
                 f"tx/сут={(n / hrs * 24) if n else 0:>8.0f} tip p50={q([r['tip'] / 1e9 for r in rs], .5)} | {c}")
    open(f"{a.out}/report.txt", "w").write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
