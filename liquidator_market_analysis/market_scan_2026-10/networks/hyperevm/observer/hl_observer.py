#!/usr/bin/env python3
"""Наблюдатель HyperLend (без отправки) — README §13.

Отвечает на вопрос «видим ли мы ликвидируемую позицию раньше победителя»:
  1. Книга: заёмщики из H4 (h4_book.json.gz) + дельта Borrow с его блока; состояние — state.json.
  2. Каждые --book-every с: HF всей книги (Multicall3 getUserAccountData) → список наблюдения HF < --watch-hf.
  3. Гейтвей RedStone каждые --gw-every с: на новую метку HYPE — один eth_call aggregate3:
     пуши свежих пакетов (allowFailure) → getUserAccountData списка → getAssetPrice резервов.
     HF < 1 после пуша → кандидат «push»; HF < 1 уже в цепи → кандидат «chain».
  4. Новые блоки: Borrow → новые заёмщики; LiquidationCall → сверка с кандидатом (фора = ts блока − наш момент).
Доход — по формуле протокола: погашаемо = min(долг крупнейшего резерва × CF, залог / бонус), премия = погашаемо ×
(бонус − 1); CF 50% (100% при HF < 0.95). Сама ликвидация не симулируется.

Выход в --out: events.jsonl (кандидаты, ликвидации, гейтвей), stdout — сводка по завершении (для run_probe.sh).

    python hl_observer.py --h1 h1_census.json --h4 ~/research/runs/hyperevm_h4_*/h4_book.json.gz \
        --out @DIR@ --duration 7200
"""
import argparse
import gzip
import json
import os
import statistics as st
import sys
import time
import urllib.request

from eth_abi import decode, encode
from eth_utils import keccak

import redstone as rs

POOL = "0x00a89d7a5a02160f20150ebea7a2b5e4879a1a8b"
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}
T_BORROW = "0x" + keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)").hex()
T_LIQ = "0x" + keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()
PUSH_MAIN = ["HYPE", "BTC", "SOL", "kHYPE_FUNDAMENTAL", "wstHYPE_FUNDAMENTAL", "beHYPE_MAIN_FUNDAMENTAL",
             "USDT", "USDC", "USDe", "sUSDe"]
PUSH_ETH = ["ETH"]


def sel(sig):
    return keccak(text=sig)[:4]


SEL_UAD = sel("getUserAccountData(address)")
SEL_PRICE = sel("getAssetPrice(address)")
SEL_BAL = sel("balanceOf(address)")
SEL_CFG = sel("getUserConfiguration(address)")


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


class Rpc:
    """Несколько узлов: первый живой; сбой → следующий."""

    def __init__(self, urls, timeout=15):
        self.urls, self.timeout, self.calls, self.errors = urls, timeout, 0, 0

    def __call__(self, m, p):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
        last = None
        for i in range(len(self.urls) * 2):
            u = self.urls[i % len(self.urls)]
            try:
                self.calls += 1
                r = json.loads(urllib.request.urlopen(urllib.request.Request(u, body, UA), timeout=self.timeout).read())
                if "error" in r:
                    last = str(r["error"])[:120]
                    self.errors += 1
                    continue
                return r["result"]
            except Exception as e:                      # noqa: BLE001
                last = str(e)[:120]
                self.errors += 1
                time.sleep(0.3)
        raise RuntimeError(f"{m}: {last}")


def agg3(R, calls, block="latest"):
    """[(to, bytes, allowFailure)] → [(ok, bytes)]."""
    data = "0x" + (sel("aggregate3((address,bool,bytes)[])") + encode(
        ["(address,bool,bytes)[]"], [[(t, af, d) for t, d, af in calls]])).hex()
    r = R("eth_call", [{"to": MC3, "data": data, "gas": hex(200_000_000)}, block])
    return decode(["(bool,bytes)[]"], bytes.fromhex(r[2:]))[0]


def u256(b, i=0):
    return int.from_bytes(b[32 * i:32 * i + 32], "big") if b and len(b) >= 32 * (i + 1) else 0


def a20(x):
    return bytes.fromhex(x[2:].rjust(40, "0")[-40:])


def adr(word):
    return "0x" + word[-40:]


class Observer:
    def __init__(self, a):
        self.a = a
        self.R = Rpc(a.rpc.split(","))
        self.RL = Rpc(a.rpc_logs.split(","))
        os.makedirs(a.out, exist_ok=True)
        self.ev = open(os.path.join(a.out, "events.jsonl"), "a")
        h1 = json.load(open(a.h1))
        hl = [p for p in h1["aave"] if p["pool"] == POOL][0]
        self.oracle = hl["oracle"]
        self.res = [r for r in hl["reserves"]]
        self._reserve_tokens(hl["provider"])
        self.state_path = os.path.join(a.state_dir, "state.json")
        self.users, self.last_block = self._load_users()
        self.hf = {}                 # user → (hf, debt$) по цепи
        self.watch = set()
        self.cand = {}               # user → первый момент кандидата
        self.gw_last_ts = 0
        self.stats = {"gw_polls": 0, "gw_err": 0, "gw_new": 0, "gw_age": [], "gw_rtt": [], "sim": 0, "sim_ms": [],
                      "push_fail": {}, "cand_push": 0, "cand_chain": 0, "liq": []}

    # ---------- книга ----------
    def _reserve_tokens(self, provider):
        dp = adr(self.R("eth_call", [{"to": provider, "data": "0x" + sel("getPoolDataProvider()").hex()}, "latest"]))
        calls = [(dp, sel("getReserveTokensAddresses(address)") + encode(["address"], [r["asset"]]), False) for r in self.res]
        calls += [(r["asset"], sel("decimals()"), True) for r in self.res]
        out = agg3(self.R, calls)
        n = len(self.res)
        for i, r in enumerate(self.res):
            w = out[i][1]
            r["aToken"], r["vDebt"] = "0x" + w[12:32].hex(), "0x" + w[76:96].hex()
            r["dec"] = u256(out[n + i][1]) if out[n + i][0] else 18

    def _load_users(self):
        if os.path.exists(self.state_path):
            s = json.load(open(self.state_path))
            log(f"состояние: {len(s['users'])} заёмщиков, блок {s['block']:,}")
            return set(s["users"]), s["block"]
        h4 = json.load(gzip.open(self.a.h4, "rt"))
        users = {p["user"].lower() for p in h4["aave"]["HyperLend"]}
        log(f"книга из H4: {len(users)} заёмщиков, блок {h4['head']:,}")
        return users, h4["head"]

    def _save(self):
        json.dump({"users": sorted(self.users), "block": self.last_block}, open(self.state_path + ".tmp", "w"))
        os.replace(self.state_path + ".tmp", self.state_path)

    def catch_up(self):
        hd = int(self.R("eth_blockNumber", []), 16)
        win = self.a.log_window
        b = self.last_block + 1
        while b <= hd:
            e = min(hd, b + win - 1)
            for x in self.RL("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": POOL, "topics": [[T_BORROW]]}]):
                self.users.add(adr(x["topics"][2]))
            b = e + 1
        log(f"дельта Borrow до {hd:,}: заёмщиков {len(self.users)}")
        self.last_block = hd
        self._save()

    def scan_book(self):
        U = sorted(self.users)
        hf = {}
        for i in range(0, len(U), 400):
            chunk = U[i:i + 400]
            out = agg3(self.R, [(POOL, SEL_UAD + encode(["address"], [x]), True) for x in chunk])
            for x, (ok, b) in zip(chunk, out):
                if ok and u256(b, 1) / 1e8 >= self.a.min_debt:
                    hf[x] = (u256(b, 5) / 1e18, u256(b, 1) / 1e8)
        self.hf = hf
        self.watch = {x for x, (h, d) in hf.items() if h < self.a.watch_hf}
        for x, (h, d) in hf.items():
            if h < 1:
                self._candidate(x, "chain", h, None, None)

    # ---------- кандидаты и доход ----------
    def _position(self, user, pushes):
        """Балансы и цены (после пушей) → премия по формуле протокола."""
        calls = list(pushes)
        k0 = len(calls)
        calls.append((POOL, SEL_CFG + encode(["address"], [user]), False))
        calls.append((POOL, SEL_UAD + encode(["address"], [user]), False))
        for r in self.res:
            calls += [(r["aToken"], SEL_BAL + encode(["address"], [user]), True),
                      (r["vDebt"], SEL_BAL + encode(["address"], [user]), True),
                      (self.oracle, SEL_PRICE + encode(["address"], [r["asset"]]), True)]
        out = agg3(self.R, calls)
        cfg = u256(out[k0][1])
        hf = u256(out[k0 + 1][1], 5) / 1e18
        coll, debt = [], []
        for i, r in enumerate(self.res):
            ab, db, px = (u256(out[k0 + 2 + 3 * i + j][1]) for j in range(3))
            px /= 1e8
            if ab and (cfg >> (2 * i + 1)) & 1 and r["lt"]:
                coll.append((r["sym"], ab / 10 ** r["dec"] * px, r["bonus"] / 1e4 - 1))
            if db:
                debt.append((r["sym"], db / 10 ** r["dec"] * px))
        if not coll or not debt:
            return {"hf": hf, "premium": 0}
        cf = 1.0 if hf < 0.95 else 0.5
        cs, cv, b = max(coll, key=lambda z: z[1])
        ds, dv = max(debt, key=lambda z: z[1])
        rep = min(dv * cf, cv / (1 + b))
        return {"hf": hf, "coll": cs, "debt": ds, "repay": round(rep, 2), "bonus": b, "premium": round(rep * b, 2),
                "coll_usd": round(sum(v for _, v, _ in coll), 2), "debt_usd": round(sum(v for _, v in debt), 2)}

    def _candidate(self, user, mode, hf, pkg_ts, pushes):
        if user in self.cand:
            return
        t = time.time()
        try:
            pos = self._position(user, pushes or [])
        except Exception as e:                          # noqa: BLE001
            pos = {"error": str(e)[:100]}
        self.cand[user] = {"t": t, "mode": mode, "pkg_ts": pkg_ts}
        self.stats["cand_" + mode] += 1
        self.emit({"type": "candidate", "user": user, "mode": mode, "hf": hf, "pkg_ts": pkg_ts, "t": t, **pos})
        log(f"кандидат {mode} {user[:10]} HF {hf:.4f} премия ${pos.get('premium', 0):,.0f} {pos.get('coll')}/{pos.get('debt')}")

    # ---------- гейтвей ----------
    def gw_tick(self, gi):
        try:
            pk, t_got, size, rtt = rs.fetch(gi)
        except Exception:                               # noqa: BLE001
            self.stats["gw_err"] += 1
            return
        self.stats["gw_polls"] += 1
        self.stats["gw_rtt"].append(rtt)
        try:
            p_hype, ts = rs.price(pk, "HYPE")
        except Exception:                               # noqa: BLE001
            return
        if ts <= self.gw_last_ts:
            return
        self.gw_last_ts = ts
        age = t_got - ts / 1000
        self.stats["gw_new"] += 1
        self.stats["gw_age"].append(age)
        pushes = []
        for adapter, feeds in ((rs.ADAPTER_MAIN, PUSH_MAIN), (rs.ADAPTER_ETH, PUSH_ETH)):
            ok = []
            for f in feeds:                             # фид без полного набора подписантов — пропустить
                try:
                    rs.pick(pk, [f])
                    ok.append(f)
                except ValueError:
                    pass
            data, _ = rs.push_calldata(pk, ok)
            pushes.append((adapter, bytes.fromhex(data[2:]), True))
        W = sorted(self.watch)
        t0 = time.time()
        try:
            out = agg3(self.R, pushes + [(POOL, SEL_UAD + encode(["address"], [x]), True) for x in W])
        except Exception as e:                          # noqa: BLE001
            log(f"sim: {str(e)[:100]}")
            return
        self.stats["sim"] += 1
        self.stats["sim_ms"].append((time.time() - t0) * 1000)
        for i, (ok, _) in enumerate(out[:len(pushes)]):
            if not ok:
                self.stats["push_fail"][i] = self.stats["push_fail"].get(i, 0) + 1
        hfp = {}
        for x, (ok, b) in zip(W, out[len(pushes):]):
            if ok:
                hfp[x] = u256(b, 5) / 1e18
                if hfp[x] < 1:
                    self._candidate(x, "push", hfp[x], ts, pushes)
        self.emit({"type": "gw", "pkg_ts": ts, "t_got": t_got, "age": round(age, 2), "hype": p_hype,
                   "rtt_ms": round(rtt * 1000), "kb": size // 1000, "watch": len(W),
                   "min_hf_push": round(min(hfp.values()), 5) if hfp else None,
                   "push_ok": [ok for ok, _ in out[:len(pushes)]]})

    # ---------- блоки ----------
    def block_tick(self):
        hd = int(self.R("eth_blockNumber", []), 16)
        if hd <= self.last_block:
            return
        lo = max(self.last_block + 1, hd - 900)
        logs = self.R("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hd), "address": POOL,
                                       "topics": [[T_BORROW, T_LIQ]]}])
        for x in logs:
            if x["topics"][0] == T_BORROW:
                self.users.add(adr(x["topics"][2]))
            else:
                self._liquidation(x)
        self.last_block = hd

    def _liquidation(self, x):
        user = adr(x["topics"][3])
        coll, debt = adr(x["topics"][1]), adr(x["topics"][2])
        w = x["data"][2:]
        d2c, got = int(w[0:64], 16), int(w[64:128], 16)
        liq = adr(w[128:192])
        n = int(x["blockNumber"], 16)
        blk = self.R("eth_getBlockByNumber", [hex(n), False])
        bts = int(blk["timestamp"], 16)
        tx = self.R("eth_getTransactionByHash", [x["transactionHash"]])
        selfpush = rs.MARKER.hex() in tx["input"]
        rd = next((r for r in self.res if r["asset"] == debt), None)
        rc = next((r for r in self.res if r["asset"] == coll), None)
        px = 0
        try:
            px = int(self.R("eth_call", [{"to": self.oracle, "data": "0x" + (SEL_PRICE + encode(["address"], [debt])).hex()},
                                          hex(n)]), 16) / 1e8
        except Exception:                               # noqa: BLE001
            pass
        rep = d2c / 10 ** (rd["dec"] if rd else 18) * px
        b = (rc["bonus"] / 1e4 - 1) if rc else 0
        c = self.cand.get(user)
        rec = {"type": "liquidation", "user": user, "block": n, "block_ts": bts, "t_seen_log": time.time(),
               "tx": x["transactionHash"], "tx_index": int(x["transactionIndex"], 16), "liquidator": liq,
               "to": tx.get("to"), "from": tx["from"], "selfpush": selfpush,
               "coll": rc["sym"] if rc else coll, "debt": rd["sym"] if rd else debt,
               "repay_usd": round(rep, 2), "premium_usd": round(rep * b, 2),
               "gas_price_gwei": int(tx.get("gasPrice", "0x0"), 16) / 1e9,
               "ours": ({"mode": c["mode"], "lead_s": round(bts - c["t"], 2), "pkg_ts": c["pkg_ts"]} if c else None),
               "in_book": user in self.users, "in_watch": user in self.watch}
        self.stats["liq"].append(rec)
        self.emit(rec)
        log(f"ЛИКВИДАЦИЯ {user[:10]} ${rep:,.0f} премия ${rep * b:,.0f} блок {n} самопуш={selfpush} "
            f"наш кандидат={'нет' if not c else c['mode'] + f' за {bts - c['t']:.1f} с'}")
        self.cand.pop(user, None)

    def emit(self, rec):
        self.ev.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.ev.flush()

    # ---------- цикл ----------
    def run(self):
        self.catch_up()
        self.scan_book()
        log(f"книга: с долгом ≥ ${self.a.min_debt:.0f} — {len(self.hf)}, в наблюдении (HF < {self.a.watch_hf}) — {len(self.watch)}")
        t_end = time.time() + self.a.duration
        nb = ng = nbook = nsave = 0
        gi = 0
        while time.time() < t_end:
            now = time.time()
            try:
                if now >= nb:
                    nb = now + self.a.block_every
                    self.block_tick()
                if now >= ng:
                    ng = now + self.a.gw_every
                    self.gw_tick(gi)
                    gi += 1
                if now >= nbook:
                    nbook = now + self.a.book_every
                    self.scan_book()
                    for u_ in [u_ for u_, c in self.cand.items() if now - c["t"] > 600]:
                        self.cand.pop(u_)               # кандидат без ликвидации 10 мин — забыть
                if now >= nsave:
                    nsave = now + 300
                    self._save()
                    log(f"жив: блок {self.last_block:,}, наблюдение {len(self.watch)}, мин HF "
                        f"{min((h for h, _ in self.hf.values()), default=0):.4f}, пакетов {self.stats['gw_new']}, "
                        f"ликвидаций {len(self.stats['liq'])}, rpc {self.R.calls}/{self.R.errors} ош")
            except Exception as e:                      # noqa: BLE001
                log(f"цикл: {str(e)[:120]}")
                time.sleep(1)
            time.sleep(0.05)
        self._save()
        self.report()

    def report(self):
        s = self.stats

        def q(v, p):
            v = sorted(v)
            return v[min(len(v) - 1, int(p * len(v)))] if v else 0
        print(f"Наблюдатель HyperLend, {self.a.duration / 3600:.1f} ч до {time.strftime('%F %T UTC', time.gmtime())}; "
              f"блок {self.last_block:,}")
        print(f"Книга: заёмщиков {len(self.users)}, с долгом ≥ ${self.a.min_debt:.0f} {len(self.hf)}, "
              f"наблюдение HF < {self.a.watch_hf}: {len(self.watch)}; мин HF {min((h for h, _ in self.hf.values()), default=0):.4f}")
        print(f"Гейтвей: опросов {s['gw_polls']}, ошибок {s['gw_err']}, новых меток HYPE {s['gw_new']}; возраст метки при "
              f"получении p10 {q(s['gw_age'], .1):.1f} p50 {q(s['gw_age'], .5):.1f} p90 {q(s['gw_age'], .9):.1f} с; "
              f"RTT p50 {q(s['gw_rtt'], .5) * 1000:.0f} мс")
        print(f"Симуляций пуш+HF: {s['sim']}, время p50 {q(s['sim_ms'], .5):.0f} мс p90 {q(s['sim_ms'], .9):.0f} мс; "
              f"пуш не прошёл (по адаптерам): {s['push_fail']}")
        print(f"Кандидаты: push {s['cand_push']}, chain {s['cand_chain']}")
        L = s["liq"]
        print(f"Ликвидаций HyperLend: {len(L)}, долг ${sum(x['repay_usd'] for x in L):,.0f}, премия по формуле "
              f"${sum(x['premium_usd'] for x in L):,.0f}; с самопушем {sum(x['selfpush'] for x in L)}; "
              f"заёмщик был в наблюдении {sum(x['in_watch'] for x in L)}; наш кандидат был {sum(1 for x in L if x['ours'])}")
        for x in L:
            o = x["ours"]
            print(f"  блок {x['block']} {x['user'][:10]} {x['coll']}/{x['debt']} ${x['repay_usd']:,.0f} премия "
                  f"${x['premium_usd']:,.0f} idx {x['tx_index']} самопуш {x['selfpush']} газ {x['gas_price_gwei']:.0f} gwei; "
                  f"мы: {'нет' if not o else o['mode'] + ' за ' + str(o['lead_s']) + ' с'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h1", required=True)
    ap.add_argument("--h4", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--state-dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--rpc", default="https://hyperliquid-rpc.publicnode.com,https://hyperliquid.drpc.org")
    ap.add_argument("--rpc-logs", default="https://hyperevm.rpc.sentio.xyz")
    ap.add_argument("--log-window", type=int, default=10000)
    ap.add_argument("--duration", type=float, default=7200)
    ap.add_argument("--min-debt", type=float, default=50)
    ap.add_argument("--watch-hf", type=float, default=1.05)
    ap.add_argument("--book-every", type=float, default=30)
    ap.add_argument("--gw-every", type=float, default=2)
    ap.add_argument("--block-every", type=float, default=1)
    a = ap.parse_args()
    Observer(a).run()


if __name__ == "__main__":
    main()
