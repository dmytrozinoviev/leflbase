#!/usr/bin/env python3
"""W1 D1 — paper detector of atomic DEX cycles on Base (no transactions are sent).

Each block (logs of the registry pools: v3 Swap / Pancake Swap / v2 + Solidly Sync) updates mid prices locally →
screen every 2-cycle (same pair, two pools) and 3-cycle (triangle, top-2 pools per directed edge) whose product of
rates after fees > 1 → exact quote of the whole cycle on a USD size grid with QSim (eth_call + state override at that
block) → net $ after gas. An episode opens at the first block N with net > 0 and is tracked block by block:
  * net at the end of N+1 — what a reactive tx (landing in N+2 at best, С3 §10) could still take = «available to us»;
  * the block and the txs that close it (swapped ≥ 2 pools of the cycle), their `to` contract = who took it;
  * stale after STALE_BLOCKS (suspected model error — check by hand).
Output: <out>/episodes.jsonl, <out>/heartbeat.log, report on exit (stdout → runner → TG).

usage: d1_detector.py <registry.json> <out_dir> <hours> [qsim_runtime.hex]
"""
import collections
import itertools
import json
import os
import signal
import statistics as st
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode

import d1_common as C

QSIM_ADDR = "0x00000000000000000000000000000000000d1d1d"
SEL_QUOTE = "0xe0d37d9e"                       # D1b: Hop + tokenOut/v4Fee/tickSpacing
SIZES_USD = [10, 25, 50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000, 25_000, 50_000]
SIZE_CAP_SHARE = 0.25            # grid ≤ 25% of the thinnest pool side (gas of eth_call, nonsense sizes)
GAS_BASE, GAS_HOP = 80_000, 110_000             # calibrated on A1: 2 hops ≈ 300k, 3 hops ≈ 410k
TIP_WEI = 5_000_000                            # 0.005 gwei — p50 of the small steady operators (A1)
L1_FEE_USD = 0.002
MIN_EDGE = 1.00003                             # screening threshold on the product of mid rates after fees
STALE_BLOCKS = 300                             # 60 s
MAX_INFLIGHT = 120                             # D1b async: backlog cap (≈ 16 threads × RTT)
MAX_QUOTES_PER_BLOCK = 8                       # D1b: 16 → 8 (272 pools: 16/block lagged 90% of blocks)
REQUOTE_EDGE = 3e-5                            # muted cycle is re-quoted only if its mid edge grew by this
REQUOTE_BLOCKS = 250                           # … or after 50 s
LOG_RPCS = ["https://base.gateway.tenderly.co", "https://base-public.nodies.app"]   # D1b: 1rpc dropped (usage limit)   # same counts 15.11
LOG_RPCS = [u for u in os.environ.get("W1_LOG_RPCS", "").split(",") if u] or LOG_RPCS   # 21.11 D1b2 override
CATCHUP_LAG = 100                              # blocks behind head → apply logs only (no new episodes)
CHECK_S = 300                                  # completeness cross-check of getLogs against a second node
POLL_S = 0.25
ANCHOR = ["USDC", "WETH", "USDT", "cbBTC", "USDbC", "EURC", "cbETH", "wstETH", "WBTC", "AERO", "VIRTUAL", "SOL",
          "cbXRP", "VVV"]                      # start token of a cycle = the first of its tokens in this list


PM = "0x498581ff718922c3f8e6a244956af099b2652b2b"          # Uniswap v4 PoolManager (D1b)
STATEVIEW = "0xa3c0c9b65bad0b08107aa264b0f3db444b867a71"
T_SWAP_V4 = C.topic("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)")
ZERO = "0x" + "0" * 40


class Pool:
    __slots__ = ("a", "dex", "kind", "t0", "t1", "fee", "stable", "d0", "d1", "px", "r0", "r1", "side",
                 "c0", "c1", "v4fee", "ts", "hooks")

    def __init__(self, p, dec):
        self.a, self.dex, self.kind = p["pool"], p["dex"], p["kind"]
        self.t0, self.t1, self.fee = p["t0"], p["t1"], p["fee_ppm"] / 1e6
        self.stable = p["kind"] == 1 and p["param"] == 1
        self.d0, self.d1 = dec[self.t0], dec[self.t1]
        self.px = None            # raw token1 per raw token0 (v3) — mid
        self.r0 = self.r1 = 0     # reserves (v2 / Solidly)
        self.side = p.get("min_side") or 0
        self.c0, self.c1 = p.get("c0", self.t0), p.get("c1", self.t1)     # v4: real currencies (0x0 = ETH)
        self.v4fee, self.ts, self.hooks = p.get("v4fee", 0), p.get("ts", 0), p.get("hooks", ZERO)

    def rate(self, zf):
        """raw out per raw in, mid, after fee; zf: token0 → token1."""
        if self.kind in (0, 3):
            if not self.px:
                return 0.0
            m = self.px if zf else 1 / self.px
        else:
            if not self.r0 or not self.r1:
                return 0.0
            if self.stable:
                x, y = self.r0 / 10 ** self.d0, self.r1 / 10 ** self.d1
                dydx = (3 * x * x * y + y ** 3) / (x ** 3 + 3 * x * y * y)          # Solidly x³y + y³x
                m = dydx * 10 ** self.d1 / 10 ** self.d0
                m = m if zf else 1 / m
            else:
                m = self.r1 / self.r0 if zf else self.r0 / self.r1
        return m * (1 - self.fee)


class Detector:
    def __init__(self, reg, out, hours, code):
        self.out, self.t_end, self.code = out, time.time() + hours * 3600, code
        self.rpc = C.Rpc()
        self.dec = {a: d for a, d in reg["tokens"].values()}
        self.sym = {a: s for s, (a, _) in reg["tokens"].items()}
        self.usd = {a: float(v) for a, v in reg["usd"].items()}
        self.pools = {p["pool"]: Pool(p, self.dec) for p in reg["pools"]}
        self.edges = collections.defaultdict(list)            # (tin, tout) → [(pool, zf)]
        for p in self.pools.values():
            self.edges[(p.t0, p.t1)].append((p, True))
            self.edges[(p.t1, p.t0)].append((p, False))
        toks = sorted({t for e in self.edges for t in e})
        self.cycles2 = [(a, b) for a, b in itertools.combinations(toks, 2) if len(self.edges[(a, b)]) >= 2]
        nb = collections.defaultdict(set)
        for a, b in self.edges:
            nb[a].add(b)
        self.tri = [(a, b, c) for a in toks for b in nb[a] if b > a for c in nb[b] if c > a and c != b and a in nb[c]]
        self.tri = sorted(set(tuple([t[0]] + sorted(t[1:])) for t in self.tri))
        # D1b: screen only cycles with a pool that moved in this block (token pair → cycles)
        self.by_pair = collections.defaultdict(list)
        for c in self.cycles2:
            self.by_pair[frozenset(c)].append(("2", c))
        for c in self.tri:
            for i in range(3):
                self.by_pair[frozenset((c[i], c[(i + 1) % 3]))].append(("3", c))
        self.v4 = {a for a, p in self.pools.items() if p.kind == 3}
        self.full_screen = True
        self._best = {}
        self.open = {}                                         # cycle key → episode
        self.muted = {}                                        # cycle key → set of pools; requote only when one moves
        self.dead = set()                                      # D1b: cycles that went stale — never requoted
        self.hist = {}                                         # D1b async: block → (touched pools, tx → pools)
        self.inflight = []                                     # [(job, future)]
        self.pending_new = set()
        self.last_b = 0
        self.negs = collections.Counter()                      # D1b: negative quotes per cycle → longer mute
        self.stats = collections.Counter()
        self.base_fee = 10_000_000
        self.f_ep = open(os.path.join(out, "episodes.jsonl"), "a")
        self.f_hb = open(os.path.join(out, "heartbeat.log"), "a")
        self.to_cache = {}
        self.last_hb = time.time()
        self.t0 = time.time()
        self.blocks = 0
        self.gaps = 0
        self.stop = False
        self.pool_ex = ThreadPoolExecutor(16)
        self.writer = ThreadPoolExecutor(1)
        self.lag = 0
        self.seen = {}                                         # block → number of our logs processed
        self.last_check = time.time()
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))

    # ---------- state ----------
    def init_state(self):
        ps = list(self.pools.values())
        reqs = [C.eth_call(STATEVIEW, C.sel("getSlot0(bytes32)") + p.a[2:]) if p.kind == 3 else
                C.eth_call(p.a, C.sel("slot0()") if p.kind == 0 else C.sel("getReserves()")) for p in ps]
        head = int(self.rpc.call("eth_blockNumber", []), 16)
        reqs = [(m, [prm[0], hex(head)]) for m, prm in reqs]
        for p, r in zip(ps, self.rpc.batch(reqs)):
            if not r or len(r) < 130:
                continue
            x = C.words(r)
            if p.kind in (0, 3):
                p.px = (x[0] / 2 ** 96) ** 2
            else:
                p.r0, p.r1 = x[0], x[1]
        self.hb(f"init: pools {len(ps)} priced {sum(1 for p in ps if p.px or p.r0)}, 2-cycles {len(self.cycles2)}, "
                f"triangles {len(self.tri)}, head {head}")
        return head

    def apply(self, lg):
        t0 = lg["topics"][0]
        if t0 == T_SWAP_V4:
            p = self.pools.get(lg["topics"][1].lower())
            if not p or p.kind != 3:
                return None
            x = C.words(lg["data"])
            p.px = (x[2] / 2 ** 96) ** 2
            p.fee = x[5] / 1e6                                   # total fee actually charged (lp + protocol)
            return p.a
        p = self.pools.get(lg["address"].lower())
        if not p:
            return None
        x = C.words(lg["data"])
        if t0 in (C.T_SWAP_V3, C.T_SWAP_PCS) and p.kind == 0:
            p.px = (x[2] / 2 ** 96) ** 2
        elif t0 in (C.T_SYNC_V2, C.T_SYNC_SOL) and p.kind != 0:
            p.r0, p.r1 = x[0], x[1]
        else:
            return None
        return p.a

    # ---------- screening ----------
    def best(self, tin, tout, k=2):
        c = self._best.get((tin, tout))                       # D1b: per-block cache (prices change only between blocks)
        if c is None:
            c = [(p.rate(zf), p, zf) for p, zf in self.edges[(tin, tout)]]
            c = [e for e in c if e[0] > 0]
            c.sort(key=lambda e: -e[0])
            self._best[(tin, tout)] = c
        return c[:k]

    def screen(self, touched):
        cands = []
        if self.full_screen:
            c2, c3 = self.cycles2, self.tri
            self.full_screen = False
        else:
            c2, c3 = set(), set()
            for a in touched:
                p = self.pools[a]
                for k, c in self.by_pair.get(frozenset((p.t0, p.t1)), ()):
                    (c2 if k == "2" else c3).add(c)
        for a, b in c2:
            ab, ba = self.best(a, b, 3), self.best(b, a, 3)
            for (r1, p1, z1), (r2, p2, z2) in itertools.product(ab, ba):
                if p1 is not p2 and r1 * r2 > MIN_EDGE:
                    cands.append((r1 * r2, [(p1, z1, a), (p2, z2, b)]))
        for c in c3:
            for order in (c, (c[0], c[2], c[1])):
                legs = [self.best(order[i], order[(i + 1) % 3]) for i in range(3)]
                for combo in itertools.product(*legs):
                    prod = combo[0][0] * combo[1][0] * combo[2][0]
                    if prod > MIN_EDGE:
                        cands.append((prod, [(combo[i][1], combo[i][2], order[i]) for i in range(3)]))
        out = {}
        for prod, hops in cands:
            # rotate so the cycle starts at the anchor token
            toks = [h[2] for h in hops]
            start = min(range(len(toks)), key=lambda i: (ANCHOR.index(self.sym[toks[i]])
                                                         if self.sym[toks[i]] in ANCHOR else 99, toks[i]))
            hops = hops[start:] + hops[:start]
            key = "|".join(f"{p.a}:{int(z)}" for p, z, _ in hops)
            if key not in out or out[key][0] < prod:
                out[key] = (prod, hops)
        return out

    # ---------- exact quote ----------
    def quote(self, hops, block):
        t_in = hops[0][2]
        px_in = self.usd.get(t_in)
        if not px_in:
            return None
        cap = SIZE_CAP_SHARE * min(p.side for p, _, _ in hops)
        sizes = [u for u in SIZES_USD if u <= cap] or SIZES_USD[:1]
        amts = [int(u / px_in * 10 ** self.dec[t_in]) for u in sizes]
        hs = [(p.hooks, 3, z, p.c0 if z else p.c1, 0, p.c1 if z else p.c0, p.v4fee, p.ts) if p.kind == 3 else
              (p.a, p.kind, z, tin, int(round(p.fee * 1e4)) if p.kind == 2 else 0, ZERO, 0, 0) for p, z, tin in hops]
        data = SEL_QUOTE + encode(["(address,uint8,bool,address,uint16,address,uint24,int24)[]", "uint256[]"],
                                  [hs, amts]).hex()
        try:
            r = self.rpc.call("eth_call", [{"to": QSIM_ADDR, "data": data, "gas": hex(45_000_000)}, hex(block),
                                           {QSIM_ADDR: {"code": self.code}}])
        except RuntimeError as e:
            self.stats["quote_err"] += 1
            if self.stats["quote_err"] <= 5:
                self.hb(f"quote error {str(e)[:160]}")
            return None
        self.stats["quotes"] += 1
        outs = decode(["uint256[]"], bytes.fromhex(r[2:]))[0]
        gas_usd = ((GAS_BASE + GAS_HOP * len(hops)) * (self.base_fee + TIP_WEI) / 1e18
                   * self.usd[C.TOKENS["WETH"][0]] + L1_FEE_USD)
        best = None
        for u, a, o in zip(sizes, amts, outs):
            if not o:
                continue
            gross = (o - a) / 10 ** self.dec[t_in] * px_in
            net = gross - gas_usd
            if best is None or net > best["net"]:
                best = {"size_usd": u, "gross": round(gross, 4), "net": round(net, 4), "gas_usd": round(gas_usd, 4)}
        return best

    # ---------- episodes ----------
    def desc(self, hops):
        return " → ".join(f"{self.sym[tin]}[{p.dex}:{p.fee * 100:.3g}%]" for p, _, tin in hops) + f" → {self.sym[hops[0][2]]}"

    def to_of(self, txh):
        if txh not in self.to_cache:
            try:
                tx = self.rpc.call("eth_getTransactionByHash", [txh])
                self.to_cache[txh] = ((tx or {}).get("to") or "").lower(), ((tx or {}).get("from") or "").lower()
            except RuntimeError:
                self.to_cache[txh] = ("?", "?")
        return self.to_cache[txh]

    def close(self, key, ep, block, reason, closers):
        """closers: [(tx hash, n pools of the cycle it swapped)]; `to`/`from` resolved off the hot loop."""
        ep.update(closed=block, dur=block - ep["N"], reason=reason)
        rec = {k: v for k, v in ep.items() if not k.startswith("_") or k == "_lag"}
        self.writer.submit(self._write, rec, closers)
        self.stats[f"closed_{reason}"] += 1
        del self.open[key]

    def _write(self, rec, closers):
        info = []
        for h, n in closers[:5]:
            to, fr = self.to_of(h)
            info.append({"tx": h, "to": to, "from": fr, "pools": n})
        rec["closers"] = info
        self.f_ep.write(json.dumps(rec) + "\n")
        self.f_ep.flush()

    def on_block(self, b, touched, txpools):
        """D1b async: the loop only keeps prices, screens and submits quotes (each pinned to its block number);
        results are applied in drain() in any order — an episode is tracked through the per-block touch history."""
        self.blocks += 1
        self._best = {}
        self.last_b = b
        self.hist[b] = (touched, txpools)
        if len(self.hist) > STALE_BLOCKS + 400:
            for k in sorted(self.hist)[:len(self.hist) - STALE_BLOCKS - 400]:
                del self.hist[k]
        if self.blocks % 50 == 0:
            self.usd[C.TOKENS["WETH"][0]] = self.mid_usd("WETH") or self.usd[C.TOKENS["WETH"][0]]
        self.drain()
        if self.lag > CATCHUP_LAG:                             # behind on logs: only keep prices
            self.stats["skipped_lag"] += 1
            self.full_screen = True
            return
        if len(self.inflight) > MAX_INFLIGHT:                  # quote backlog: screen later (counted, not hidden)
            self.stats["skipped_backlog"] += 1
            self.full_screen = True
            return
        cands = self.screen(touched)
        self.stats["cands"] += len(cands)
        n = 0
        for key, (prod, hops) in sorted(cands.items(), key=lambda kv: -kv[1][0]):
            if key in self.open or key in self.dead or key in self.pending_new:
                continue
            m = self.muted.get(key)
            k = min(self.negs[key], 8)
            if m and prod - 1 < m[0] + REQUOTE_EDGE * (1 + k) and b - m[1] < REQUOTE_BLOCKS * (1 + k):
                continue
            if n >= MAX_QUOTES_PER_BLOCK:
                self.stats["quote_capped"] += 1
                break
            n += 1
            self.pending_new.add(key)
            self.submit(("new", key, hops, b, prod))

    def submit(self, job):
        fut = self.pool_ex.submit(self.quote, job[2] if job[0] == "new" else self.open[job[1]]["_hops"], job[3])
        self.inflight.append((job, fut))

    def drain(self):
        done, keep = [], []
        for job, fut in self.inflight:
            (done if fut.done() else keep).append((job, fut))
        self.inflight = keep
        self.stats["inflight_max"] = max(self.stats["inflight_max"], len(keep))
        for job, fut in done:
            q = fut.result()
            if job[0] == "new":
                _, key, hops, b, prod = job
                self.pending_new.discard(key)
                if self.last_b - b > STALE_BLOCKS:
                    self.stats["late_drop"] += 1
                    continue
                if not q or q["net"] <= 0:
                    self.muted[key] = (prod - 1, b)
                    self.negs[key] += 1
                    self.stats["neg"] += 1
                    continue
                self.muted.pop(key, None)
                self.open[key] = {"N": b, "t": int(time.time()), "cycle": self.desc(hops), "hops": len(hops),
                                  "pools": sorted({p.a for p, _, _ in hops}), "edge_mid": round(prod - 1, 6),
                                  "net_N": q["net"], "gross_N": q["gross"], "size_usd": q["size_usd"],
                                  "gas_usd": q["gas_usd"], "net_max": q["net"], "net_N1": None, "_hops": hops,
                                  "_cur": b, "_busy": False, "_lag": self.last_b - b}
                self.stats["opened"] += 1
            else:
                _, key, _, b = job
                ep = self.open.get(key)
                if not ep:
                    continue
                ep["_busy"] = False
                pools = set(ep["pools"])
                if b == ep["N"] + 1:
                    ep["net_N1"] = q["net"] if q else None
                if not q or q["net"] <= 0:
                    txpools = self.hist.get(b, (set(), {}))[1]
                    closers = sorted({h for h, ps in txpools.items() if len(ps & pools) >= 2}) or \
                        sorted({h for h, ps in txpools.items() if ps & pools})
                    self.close(key, ep, b, "taken" if closers else "moved",
                               [(h, len(txpools[h] & pools)) for h in closers])
                    continue
                ep["net_max"] = max(ep["net_max"], q["net"])
                ep["_cur"] = b
        # advance every idle open episode to the next block where one of its pools was touched
        for key, ep in list(self.open.items()):
            if ep["_busy"]:
                continue
            pools = set(ep["pools"])
            nb = next((x for x in range(ep["_cur"] + 1, self.last_b + 1) if self.hist.get(x, (set(),))[0] & pools), None)
            upto = (nb - 1) if nb else self.last_b
            if ep["net_N1"] is None and upto >= ep["N"] + 1:
                ep["net_N1"] = ep["net_N"]                     # untouched through N+1 → still there
            if nb:
                ep["_busy"] = True
                ep["_cur"] = nb - 1
                self.submit(("track", key, None, nb))
            else:
                ep["_cur"] = upto
                if self.last_b - ep["N"] >= STALE_BLOCKS:
                    self.dead.add(key)
                    self.close(key, ep, self.last_b, "stale", [])

    def check(self, b0, b1, addrs, topics, used):
        other = next(u for u in LOG_RPCS if u != used)
        try:
            lg = self.rpc.call("eth_getLogs", [{"fromBlock": hex(b0), "toBlock": hex(b1), "address": addrs,
                                                "topics": topics}], url=other)
        except RuntimeError as e:
            self.stats["check_err"] += 1
            return
        n_other = len(lg)
        n_ours = sum(self.seen.get(b, 0) for b in range(b0, b1 + 1))
        self.stats["checks"] += 1
        if n_other != n_ours:
            self.stats["check_mismatch"] += 1
            self.hb(f"COMPLETENESS mismatch {b0}-{b1}: ours {n_ours} vs {other} {n_other}")

    def mid_usd(self, s):
        es = self.best(C.TOKENS[s][0], C.TOKENS["USDC"][0], 1)
        if not es:
            return None
        r = es[0][0]
        return r * 10 ** self.dec[C.TOKENS[s][0]] / 1e6

    # ---------- loop ----------
    def hb(self, msg):
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
        self.f_hb.write(line + "\n")
        self.f_hb.flush()
        print(line, file=sys.stderr, flush=True)

    def run(self):
        last = self.init_state()
        addrs = [a for a, p in self.pools.items() if p.kind != 3]
        topics = [[C.T_SWAP_V3, C.T_SWAP_PCS, C.T_SYNC_V2, C.T_SYNC_SOL]]
        logs_url = LOG_RPCS[0]
        while not self.stop and time.time() < self.t_end:
            try:
                head = int(self.rpc.call("eth_blockNumber", [], url=logs_url), 16) - 1     # 1 block behind: index lag
                if head <= last:
                    time.sleep(POLL_S)
                    continue
                to = min(head, last + 25)
                logs = self.rpc.call("eth_getLogs", [{"fromBlock": hex(last + 1), "toBlock": hex(to),
                                                      "address": addrs, "topics": topics}], url=logs_url)
                if self.v4:
                    logs += self.rpc.call("eth_getLogs", [{"fromBlock": hex(last + 1), "toBlock": hex(to), "address": PM,
                                                           "topics": [T_SWAP_V4, sorted(self.v4)]}], url=logs_url)
                if self.blocks % 25 == 0:
                    hdr = self.rpc.call("eth_getBlockByNumber", [hex(to), False], url=logs_url)
                    self.base_fee = int(hdr.get("baseFeePerGas", "0x0"), 16) or self.base_fee
            except RuntimeError as e:
                self.stats["poll_err"] += 1
                logs_url = LOG_RPCS[self.stats["poll_err"] % len(LOG_RPCS)]
                self.hb(f"poll error → {logs_url}: {str(e)[:120]}")
                time.sleep(1)
                continue
            by_b = collections.defaultdict(list)
            for lg in logs:
                by_b[int(lg["blockNumber"], 16)].append(lg)
            for b in range(last + 1, to + 1):
                touched, txpools = set(), collections.defaultdict(set)
                for lg in sorted(by_b.get(b, []), key=lambda x: (int(x["transactionIndex"], 16), int(x["logIndex"], 16))):
                    a = self.apply(lg)
                    if a:
                        touched.add(a)
                        txpools[lg["transactionHash"]].add(a)
                self.stats["logs"] += len(by_b.get(b, []))
                self.seen[b] = sum(1 for lg in by_b.get(b, []) if lg["address"].lower() != PM)   # check covers v2/v3 only
                self.lag = head - b
                self.on_block(b, touched, txpools)
            if time.time() - self.last_check > CHECK_S and to - 60 in self.seen:
                self.last_check = time.time()
                self.check(to - 60, to - 30, addrs, topics, logs_url)
                self.seen = {k: v for k, v in self.seen.items() if k > to - 400}
            self.lag = head - to
            self.stats["lag_max"] = max(self.stats["lag_max"], self.lag)
            last = to
            if time.time() - self.last_hb > 600:
                self.last_hb = time.time()
                self.hb(f"block {last} lag {self.lag} blocks {self.blocks} open {len(self.open)} stats {dict(self.stats)} "
                        f"rpc_err {self.rpc.err} base_fee {self.base_fee / 1e9:.4f} gwei")
        t_w = time.time()
        while self.inflight and time.time() - t_w < 120:       # D1b async: let pending quotes finish
            time.sleep(0.5)
            self.drain()
        for key, ep in list(self.open.items()):
            self.close(key, ep, last, "end", [])
        self.hb(f"end at block {last}, blocks {self.blocks}, stats {dict(self.stats)}")
        self.writer.shutdown(wait=True)
        self.f_ep.close()
        print(report(os.path.join(self.out, "episodes.jsonl"), self.blocks))


def report(path, blocks=None):
    eps = []
    for line in open(path):
        e = json.loads(line)
        e.pop("_hops", None)
        eps.append(e)
    if not eps:
        return "D1: эпизодов нет"
    span = (max(e["closed"] for e in eps) - min(e["N"] for e in eps)) if not blocks else blocks
    hrs = max(span, 1) * 0.2 / 3600                       # Denim: 0.2 s per block
    real = [e for e in eps if e["reason"] != "stale"]
    avail = [e for e in real if (e.get("net_N1") or 0) > 0]
    lines = [f"W1 D1 бумажный детектор: эпизодов {len(eps)} за {hrs:.1f} ч"
             + (f", блоков {blocks}" if blocks else ""),
             f"причины: {dict(collections.Counter(e['reason'] for e in eps))}",
             f"ВСЕГО net в блоке N: ${sum(e['net_N'] for e in real):,.2f}  (≈ ${sum(e['net_N'] for e in real) / hrs * 24:,.0f}/сут)",
             f"ДОСТУПНО НАМ (живо в конце N+1 → наша tx в N+2): {len(avail)} эп., "
             f"${sum(e['net_N1'] for e in avail):,.2f} (≈ ${sum(e['net_N1'] for e in avail) / hrs * 24:,.0f}/сут)",
             f"stale (> 60 с — проверить модель): {sum(1 for e in eps if e['reason'] == 'stale')}, "
             f"net ${sum(e['net_N'] for e in eps if e['reason'] == 'stale'):,.2f}"]
    if real:
        lines.append(f"длительность блоков p50 {st.median(e['dur'] for e in real):.0f}, "
                     f"закрыты в N+1: {sum(1 for e in real if e['dur'] <= 1)}, N+2: {sum(1 for e in real if e['dur'] == 2)}, "
                     f"> N+2: {sum(1 for e in real if e['dur'] > 2)}")
        lines.append(f"net/эпизод p50 ${st.median(e['net_N'] for e in real):.3f} p90 "
                     f"${sorted(e['net_N'] for e in real)[int(0.9 * (len(real) - 1))]:.3f}; "
                     f"размер p50 ${st.median(e['size_usd'] for e in real):,.0f}")
    who = collections.Counter()
    who_usd = collections.defaultdict(float)
    for e in real:
        if e["reason"] == "taken" and e["closers"]:
            to = e["closers"][0]["to"]
            who[to] += 1
            who_usd[to] += e["net_N"]
    lines.append("кто забирает (to первой закрывшей tx): " + ", ".join(
        f"{a[:10]} {n} эп. ${who_usd[a]:,.0f}" for a, n in who.most_common(12)))
    cyc = collections.defaultdict(lambda: [0, 0.0, 0.0])
    for e in real:
        c = cyc[e["cycle"]]
        c[0] += 1
        c[1] += e["net_N"]
        c[2] += e.get("net_N1") or 0 if (e.get("net_N1") or 0) > 0 else 0
    lines.append("топ циклов (эп., net N, доступно N+1):")
    for k, (n, s1, s2) in sorted(cyc.items(), key=lambda kv: -kv[1][1])[:15]:
        lines.append(f"  {n:4d} ${s1:8.2f} ${s2:8.2f}  {k}")
    return "\n".join(lines)


def main():
    if sys.argv[1] == "report":
        print(report(sys.argv[2]))
        return
    reg = json.load(open(sys.argv[1]))
    out, hours = sys.argv[2], float(sys.argv[3])
    code_path = sys.argv[4] if len(sys.argv) > 4 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                                                   "d1", "qsim_runtime.hex")
    code = open(code_path).read().strip()
    code = code if code.startswith("0x") else "0x" + code
    os.makedirs(out, exist_ok=True)
    Detector(reg, out, hours, code).run()


if __name__ == "__main__":
    main()
