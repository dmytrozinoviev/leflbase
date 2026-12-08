#!/usr/bin/env python3
"""R2 W1 С5 — скан Base «что сломается 05.11 18:00» (гипотеза D4).

Denim: блок 200 мс вместо 2 с, `block.timestamp` остаётся в секундах. Ломается только логика на номере блока.

A. Лендинги Compound-v2-типа: проценты «на блок» → после Denim в 10 раз быстрее по времени.
   `AccrueInterest` за --days (Tenderly, окна 1000 блоков) + `getAllMarkets()` каждого comptroller.
B. Потребители TWAP UniV3/Slipstream: трассы --blocks блоков за --hours (drpc, callTracer) → вызовы `observe()`.
C. Наш периметр: трасса `price()` оракулов Morpho Base (займы ≥ $1k) и `getUnderlyingPrice` Moonwell.
Пулы из B+C: буфер наблюдений, покрытие сейчас / после Denim / худший случай.

Механика буфера (проверено на Base Sepolia 29.10): `Oracle.write` пишет не чаще раза на секунду `block.timestamp`,
поэтому после Denim наблюдение не чаще 1/с (было 1/2 с) — покрытие падает максимум в 2 раза.
Модель: сейчас доля блоков с записью f = 2/s_now → μ = −ln(1−f)/2 записей/с (Пуассон); после — 1/s_after = 1−e^(−μ).
Худший случай (пролив, свапы каждую секунду): card × 1 с.

  python c5_d4_scan.py --out DIR [--days 30] [--hours 24] [--blocks 600]
"""
import argparse, collections, json, math, os, sys, threading, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

from eth_utils import keccak

CALL = "https://base-rpc.publicnode.com"
TRACES = ["https://base.drpc.org", "https://base.gateway.tenderly.co"]   # по кругу; оба режут публичный тариф по IP
LOGS = "https://base.gateway.tenderly.co"
SOURCIFY = "https://sourcify.dev/server/v2/contract/8453"
MORPHO_API = "https://blue-api.morpho.org/graphql"
MOONWELL_COMPTROLLER = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
DENIM_TS = 1793901600
T_ACCRUE = ["0x4dec04e750ca11537cabcd8a9eab06494de08da3735bc8871cd41250e190bc04",   # AccrueInterest(uint256×4)
            "0x875352fb3fadeb8c0be7cbbe8ff761b308fa7033470cd0287f02f3436fd76cb9"]   # AccrueInterest(uint256×3)
OBSERVE = "0x883bdbfd"
BPY_2S = 15_768_000


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def sel(sig):
    return "0x" + keccak(text=sig)[:4].hex()


def rpc(url, method, params, tries=8):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "r2-c5"})
            r = json.load(urllib.request.urlopen(req, timeout=60))
            if "error" in r:
                msg = str(r["error"])
                if "rate" in msg.lower() or "limit" in msg.lower():
                    time.sleep(2 + 3 * i); continue
                return None, msg
            return r["result"], None
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 + 3 * i); continue
            return None, f"HTTP {e.code}"
        except Exception as e:  # сеть
            time.sleep(1 + 2 * i); err = str(e)
    return None, "retries"


def trace_rpc(method, params, rounds=6):
    """Трасса: провайдеры по кругу, при отказе обоих — пауза 20 с; None после rounds кругов."""
    e = None
    for i in range(rounds):
        for url in TRACES:
            r, e = rpc(url, method, params, tries=2)
            if r is not None:
                return r, None
        time.sleep(20)
    return None, e


def ec(to, data, block="latest"):
    if not data.startswith("0x"):
        data = sel(data)
    r, _ = rpc(CALL, "eth_call", [{"to": to, "data": data}, block], tries=3)
    return r if r and r != "0x" else None


def words(h):
    h = h[2:]
    return [h[i:i + 64] for i in range(0, len(h), 64)]


def u(h):
    # первое слово: делегаторы Cream-типа (crUSDC 0xa207…) отдают uint с хвостом из пустых слов — целиком это 1e150 % APR
    return int(h[2:66], 16) if h else None


def s256(w):
    v = int(w, 16)
    return v - (1 << 256) if v >> 255 else v


def addr(h):
    return "0x" + h[-40:] if h else None


def string(h):
    if not h:
        return ""
    try:
        b = bytes.fromhex(h[2:])
        if len(b) == 32:
            return b.rstrip(b"\0").decode(errors="ignore")
        n = int.from_bytes(b[32:64], "big")
        return b[64:64 + n].decode(errors="ignore")
    except Exception:
        return ""


_price_cache = {}


def price_usd(token):
    if token in _price_cache:
        return _price_cache[token]
    p = None
    try:
        req = urllib.request.Request(f"https://api.dexpaprika.com/networks/base/tokens/{token}", headers={"User-Agent": "r2-c5"})
        d = json.load(urllib.request.urlopen(req, timeout=20))
        p = (d.get("summary") or {}).get("price_usd")
    except Exception:
        pass
    _price_cache[token] = p
    return p


_name_cache = {}


def contract_name(a):
    """Имя контракта: Sourcify (верифицированный исходник) и/или name()/symbol() (Blockscout с Hetzner — Cloudflare)."""
    if a in _name_cache:
        return _name_cache[a]
    parts = []
    try:
        req = urllib.request.Request(f"{SOURCIFY}/{a}?fields=compilation", headers={"User-Agent": "r2-c5"})
        d = json.load(urllib.request.urlopen(req, timeout=20))
        parts.append((d.get("compilation") or {}).get("name") or "")
    except Exception:
        pass
    parts.append(string(ec(a, "name()")) or string(ec(a, "symbol()")))
    n = " ".join(x for x in parts if x)
    _name_cache[a] = n
    return n


# ---------------------------------------------------------------- A. лендинги
def scan_lending(head, days, out):
    span = int(days * 86400 / 2)
    seen = collections.Counter()
    errs = 0
    for lo in range(head - span, head, 1000):
        r, e = rpc(LOGS, "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(min(lo + 999, head)), "topics": [T_ACCRUE]}])
        if e:
            errs += 1
            continue
        for l in r:
            seen[l["address"].lower()] += 1
        time.sleep(0.4)
        if (lo - head + span) % 100000 < 1000:
            log(f"A: {lo - head + span}/{span} блоков, адресов {len(seen)}, ошибок {errs}")
    comps = {}
    for a in seen:
        c = addr(ec(a, "comptroller()"))
        if c:
            comps.setdefault(c, set()).add(a)
    log(f"A: эмитентов {len(seen)}, comptroller-ов {len(comps)}")
    markets = {}
    now_ts = int(time.time())
    for c, ms in comps.items():
        allm = ec(c, "getAllMarkets()")
        if allm:
            w = words(allm)
            n = int(w[1], 16)
            ms |= {addr(x) for x in w[2:2 + n]}
        for m in ms:
            abn, abt = u(ec(m, "accrualBlockNumber()")), u(ec(m, "accrualBlockTimestamp()"))
            tb = u(ec(m, "isTimeBased()"))
            if abt is not None:
                mode = "timestamp"
            elif abn is not None and abn > 1_000_000_000:
                mode = "timestamp"          # Venus-подобные: в поле номера блока лежит время
            elif tb == 1:
                mode = "timestamp"
            elif abn is not None:
                mode = "block"
            else:
                mode = "?"
            row = {"market": m, "comptroller": c, "symbol": string(ec(m, "symbol()")), "mode": mode,
                   "accrual": abt or abn, "events_window": seen.get(m, 0)}
            if mode == "block":
                rate = u(ec(m, "borrowRatePerBlock()")) or 0
                irm = addr(ec(m, "interestRateModel()"))
                bpy = u(ec(irm, "blocksPerYear()")) if irm else None
                tbor = u(ec(m, "totalBorrows()")) or 0
                und = addr(ec(m, "underlying()"))
                dec = u(ec(und, "decimals()")) if und else 18
                p = price_usd(und) if und else None
                row.update(irm=irm, blocksPerYear=bpy, underlying=und,
                           apr_now=rate * (bpy or BPY_2S) / 1e18, apr_denim=rate * 5 * 86400 * 365 / 1e18,
                           borrows=tbor / 10 ** (dec or 18), borrows_usd=(tbor / 10 ** (dec or 18) * p) if p else None,
                           stale_blocks=head - abn if abn else None)
            markets[m] = row
    json.dump({"emitters": dict(seen), "markets": markets}, open(os.path.join(out, "a_lending.json"), "w"), indent=1)
    return markets, len(seen), errs


# ---------------------------------------------------------------- B. потребители TWAP
def walk(c, top_to, acc, path):
    inp = c.get("input") or ""
    if inp.startswith(OBSERVE) and len(inp) >= 138:
        d = inp[10:]
        try:
            n = int(d[64:128], 16)
            secs = [int(d[128 + 64 * i:192 + 64 * i], 16) for i in range(min(n, 16))]
        except ValueError:
            secs = []
        acc.append({"pool": c.get("to", "").lower(), "caller": c.get("from", "").lower(), "top": top_to,
                    "chain": path[-3:], "window": max(secs) if secs else 0, "secs": secs,
                    "reverted": bool(c.get("error"))})
    for s in c.get("calls") or []:
        walk(s, top_to, acc, path + [(c.get("to") or "").lower()])


def scan_traces(head, hours, nblocks, out):
    span = int(hours * 3600 / 2)
    step = max(1, span // nblocks)
    calls, ok, err, streak = [], 0, 0, 0
    txs_total = 0
    for i, b in enumerate(range(head - span, head, step)):
        r, e = trace_rpc("debug_traceBlockByNumber", [hex(b), {"tracer": "callTracer"}])
        if r is None:
            err += 1; streak += 1
            if streak >= 40:
                log(f"B: 40 блоков подряд без трассы ({e}) — стоп, отчёт по {ok} блокам")
                break
            continue
        ok += 1; streak = 0
        for t in r:
            txs_total += 1
            res = t.get("result") or {}
            acc = []
            walk(res, (res.get("to") or "").lower(), acc, [])
            for x in acc:
                x["tx"] = t.get("txHash"); x["block"] = b
            calls += acc
        if i % 50 == 0:
            log(f"B: {i}/{nblocks} блоков, observe-вызовов {len(calls)}, ошибок {err}")
        time.sleep(1.0)
    json.dump({"blocks_ok": ok, "blocks_err": err, "step": step, "txs": txs_total, "calls": calls},
              open(os.path.join(out, "b_observe_calls.json"), "w"))
    return calls, ok, err, txs_total


# ---------------------------------------------------------------- C. наш периметр
def morpho_markets():
    items, skip = [], 0
    while True:
        q = ('{ markets(first: 1000, skip: %d, where:{chainId_in:[8453], borrowAssetsUsd_gte: 1000}) { items { marketId oracle{address} lltv '
             'loanAsset{symbol} collateralAsset{symbol} state{borrowAssetsUsd} } } }' % skip)
        req = urllib.request.Request(MORPHO_API, data=json.dumps({"query": q}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "r2-c5"})
        d = json.load(urllib.request.urlopen(req, timeout=60))
        page = d["data"]["markets"]["items"]
        items += page
        if len(page) < 1000:
            break
        skip += 1000
    return [m for m in items if m.get("oracle") and ((m.get("state") or {}).get("borrowAssetsUsd") or 0) >= 1000]


def trace_call(to, data):
    r, e = trace_rpc("debug_traceCall", [{"to": to, "data": data}, "latest", {"tracer": "callTracer"}], rounds=3)
    acc = []
    if r:
        walk(r, to.lower(), acc, [])
    return acc, e


def scan_perimeter(out):
    rows = []
    mk = morpho_markets()
    log(f"C: Morpho рынков с займами ≥ $1k: {len(mk)}")
    by_oracle = collections.defaultdict(list)
    for m in mk:
        by_oracle[m["oracle"]["address"].lower()].append(m)
    for i, (o, ms) in enumerate(by_oracle.items()):
        if i % 20 == 0:
            log(f"C: оракул {i}/{len(by_oracle)}")
        acc, e = trace_call(o, sel("price()"))
        usd = sum(m["state"]["borrowAssetsUsd"] for m in ms)
        names = ", ".join(f'{(m["collateralAsset"] or {}).get("symbol")}/{m["loanAsset"]["symbol"]}' for m in ms[:3])
        rows.append({"proto": "Morpho", "oracle": o, "markets": names, "n": len(ms), "borrow_usd": usd,
                     "observe": acc, "err": e})
        time.sleep(0.3)
    allm = ec(MOONWELL_COMPTROLLER, "getAllMarkets()")
    mw_oracle = addr(ec(MOONWELL_COMPTROLLER, "oracle()"))
    if allm and mw_oracle:
        w = words(allm)
        for m in [addr(x) for x in w[2:2 + int(w[1], 16)]]:
            acc, e = trace_call(mw_oracle, sel("getUnderlyingPrice(address)") + m[2:].rjust(64, "0"))
            rows.append({"proto": "Moonwell", "oracle": mw_oracle, "markets": string(ec(m, "symbol()")), "n": 1,
                         "borrow_usd": None, "observe": acc, "err": e, "mtoken": m})
            time.sleep(0.3)
    for r in rows:
        if r["err"]:
            time.sleep(3)
            data = sel("price()") if r["proto"] == "Morpho" else \
                sel("getUnderlyingPrice(address)") + r["mtoken"][2:].rjust(64, "0")
            r["observe"], r["err"] = trace_call(r["oracle"], data)
    log(f"C: после повтора ошибок трассы {sum(1 for r in rows if r['err'])}")
    json.dump(rows, open(os.path.join(out, "c_perimeter.json"), "w"), indent=1)
    return rows


# ---------------------------------------------------------------- пулы
def analyze_pool(p, head_ts):
    s0 = ec(p, "slot0()")
    if not s0 or len(words(s0)) < 5:
        return None
    w = words(s0)
    idx, card, card_next = int(w[2], 16), int(w[3], 16), int(w[4], 16)
    if card == 0:
        return None

    def obs(i):
        o = ec(p, sel("observations(uint256)") + hex(i)[2:].rjust(64, "0"))
        if not o:
            return None
        ow = words(o)
        return int(ow[0], 16), int(ow[3], 16) == 1

    nxt = obs((idx + 1) % card)
    full = bool(nxt and nxt[1])
    oldest = nxt[0] if full else (obs(0) or (head_ts, True))[0]
    cov_now = max(1, head_ts - oldest)
    n_obs = card if full else max(1, idx + 1)
    s_now = max(2.0, cov_now / n_obs)
    f = min(0.999, 2.0 / s_now)
    mu = -math.log(1 - f) / 2
    s_after = 1 / (1 - math.exp(-mu))
    t0, t1 = addr(ec(p, "token0()")), addr(ec(p, "token1()"))
    sym = f'{string(ec(t0, "symbol()"))}/{string(ec(t1, "symbol()"))}' if t0 and t1 else "?"
    return {"pool": p, "pair": sym, "card": card, "card_next": card_next, "full": full,
            "cov_now": cov_now, "s_now": s_now, "cov_after": card * s_after if full else None,
            "cov_worst": card * 1.0, "kind": "slipstream" if len(w) == 6 else "univ3"}


def verdict(win, pa):
    if win <= 0:
        return "—"
    if not pa["full"]:
        return "✅ буфер не заполнен"
    if win > pa["cov_now"]:
        return "⚫ уже сейчас OLD"
    if pa["cov_after"] and win > pa["cov_after"]:
        return "🔴 OLD после Denim"
    if win > pa["cov_worst"]:
        return "🟡 OLD в пролив"
    return "✅"


def fmt_s(x):
    if x is None:
        return "—"
    return f"{x / 3600:.1f}ч" if x >= 7200 else (f"{x / 60:.0f}м" if x >= 120 else f"{x:.0f}с")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--blocks", type=int, default=600)
    ap.add_argument("--skip", default="", help="a,b,c — пропустить части (смоук)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    head = int(rpc(CALL, "eth_blockNumber", [])[0], 16)
    head_ts = int(rpc(CALL, "eth_getBlockByNumber", [hex(head), False])[0]["timestamp"], 16)
    log(f"head {head} ts {head_ts}; до Denim {(DENIM_TS - head_ts) / 3600:.1f} ч")

    res = {}
    th = None
    if "a" not in a.skip:
        th = threading.Thread(target=lambda: res.update(a=scan_lending(head, a.days, a.out)), daemon=True)
        th.start()
    calls, bok, berr, btx = scan_traces(head, a.hours, a.blocks, a.out) if "b" not in a.skip else ([], 0, 0, 0)
    perim = scan_perimeter(a.out) if "c" not in a.skip else []

    # потребители по пулам
    cons = collections.defaultdict(lambda: collections.defaultdict(lambda: {"n": 0, "win": 0, "tops": collections.Counter(),
                                                                            "rev": 0, "tx": None}))
    calls_twap = [c for c in calls if c["window"] > 0]
    for c in calls_twap:
        k = cons[c["pool"]][c["caller"]]
        k["n"] += 1; k["win"] = max(k["win"], c["window"]); k["tops"][c["top"]] += 1; k["rev"] += c["reverted"]
        k["tx"] = k["tx"] or c["tx"]
    perim_pools = {}
    for r in perim:
        for c in r["observe"]:
            if c["window"] > 0:
                perim_pools.setdefault(c["pool"], []).append((r, c["window"]))
    pools = set(cons) | set(perim_pools)
    log(f"пулов на разбор: {len(pools)}")
    with ThreadPoolExecutor(6) as ex:
        pa = {p: x for p, x in zip(pools, ex.map(lambda p: analyze_pool(p, head_ts), pools)) if x}
    # прокси-цепочки «вызывающий → пул», где вызывающий сам не пул
    rows = []
    for p, cs in cons.items():
        if p not in pa:
            continue
        for caller, k in cs.items():
            if caller in pa:
                continue
            rows.append({"pool": p, "caller": caller, **{x: k[x] for x in ("n", "win", "rev", "tx")},
                         "top": k["tops"].most_common(1)[0][0], "tops": len(k["tops"]), "v": verdict(k["win"], pa[p])})
    # группировка потребителей: один top-контракт (роутер/хранилище) — одна строка
    agg = collections.defaultdict(lambda: {"n": 0, "callers": set(), "pools": set(), "win": 0, "worst": "✅", "tx": None})
    order = ["⚫ уже сейчас OLD", "🔴 OLD после Denim", "🟡 OLD в пролив", "✅ буфер не заполнен", "✅", "—"]
    for r in rows:
        g = agg[r["caller"]]
        g["n"] += r["n"]; g["callers"].add(r["top"]); g["pools"].add(r["pool"]); g["win"] = max(g["win"], r["win"])
        g["tx"] = g["tx"] or r["tx"]
        if order.index(r["v"]) < order.index(g["worst"]):
            g["worst"] = r["v"]
    for caller, g in agg.items():
        g["name"] = contract_name(caller)
    json.dump({"pools": pa, "rows": rows}, open(os.path.join(a.out, "pools.json"), "w"), indent=1, default=list)

    if th:
        th.join()
    lend, n_emit, lerr = res.get("a", ({}, 0, 0))

    # ---------------- отчёт (начало уходит в TG — итог первым)
    out = []
    P = out.append
    blk_m = [m for m in lend.values() if m["mode"] == "block"]
    blk_usd = sum(m.get("borrows_usd") or 0 for m in blk_m)
    red = [g for g in agg.values() if g["worst"].startswith(("🔴", "⚫"))]
    yel = [g for g in agg.values() if g["worst"].startswith("🟡")]
    per_obs = [r for r in perim if r["observe"]]
    P(f"С5 D4 Base «что сломается 05.11» — head {head}")
    P(f"A лендинги: эмитентов AccrueInterest {n_emit} за {a.days:g} сут; рынков Compound-типа {len(lend)}, "
      f"«на блок» {len(blk_m)} (займы ${blk_usd:,.0f})")
    P(f"B TWAP: блоков {bok}/{bok + berr}, tx {btx}, observe-вызовов {len(calls)} (с окном > 0: {len(calls_twap)}), пулов {len(pa)}, "
      f"потребителей {len(agg)}: 🔴/⚫ {len(red)}, 🟡 {len(yel)}")
    P(f"C периметр: оракулов Morpho {sum(1 for r in perim if r['proto'] == 'Morpho')}, рынков Moonwell "
      f"{sum(1 for r in perim if r['proto'] == 'Moonwell')}; с observe {len(per_obs)} "
      f"(займы ${sum(r['borrow_usd'] or 0 for r in per_obs):,.0f})")
    P("")
    P("== A. Рынки «на блок» (APR сейчас → после Denim при той же ставке на блок) ==")
    for m in sorted(blk_m, key=lambda m: -(m.get("borrows_usd") or 0)):
        P(f"  {m['symbol']:<12} {m['market']} comp {m['comptroller'][:10]} займы ${m.get('borrows_usd') or 0:,.0f} "
          f"APR {m['apr_now'] * 100:.1f}% → {m['apr_denim'] * 100:.1f}% bpy {m.get('blocksPerYear')} "
          f"посл.начисление {m.get('stale_blocks')} бл назад")
    by_c = collections.Counter((m["comptroller"], m["mode"]) for m in lend.values())
    P("  comptroller-ы: " + "; ".join(f"{c[:10]} {md}×{n}" for (c, md), n in sorted(by_c.items())))
    P("")
    P("== B. Потребители observe() (контракт, вызывающий пул; окно — макс. secondsAgo) ==")
    for caller, g in sorted(agg.items(), key=lambda kv: (order.index(kv[1]["worst"]), -kv[1]["n"])):
        ps = list(g["pools"])
        cov = "; ".join(f'{pa[p]["pair"]} card {pa[p]["card"]} сейчас {fmt_s(pa[p]["cov_now"])} '
                        f'после {fmt_s(pa[p]["cov_after"])} пролив {fmt_s(pa[p]["cov_worst"])}' for p in ps[:2])
        P(f"  {g['worst']:<20} окно ≤{fmt_s(g['win']):>5} {caller} [{g['name'][:40]}] вызовов {g['n']} "
          f"tx.to {len(g['callers'])} пулов {len(ps)} | {cov} | tx {g['tx']}")
    P("")
    P("== C. Периметр le-base: оракулы с observe() ==")
    for r in per_obs:
        vs = []
        for c in r["observe"]:
            p = pa.get(c["pool"])
            vs.append(f'{p["pair"] if p else c["pool"]} окно {fmt_s(c["window"])} → {verdict(c["window"], p) if p else "?"}')
        P(f"  {r['proto']} {r['markets']} (n={r['n']}, ${r['borrow_usd'] or 0:,.0f}) oracle {r['oracle']}: " + "; ".join(vs))
    if not per_obs:
        P("  нет — ни один оракул Morpho (займы ≥ $1k) и Moonwell не читает TWAP")
    errs = [r for r in perim if r["err"]]
    if errs:
        P(f"  ошибок трассы: {len(errs)} ({errs[0]['err'][:80]})")
    P(f"ошибки: A getLogs {lerr} окон; B трасс {berr}")
    print("\n".join(out))


if __name__ == "__main__":
    main()
