#!/usr/bin/env python3
"""Base Moonwell (12.10), шаг 2 к ms_mw_check.py: b0 с учётом неначисленных процентов и кэш залога.

Compound v2: getAccountLiquidity считает долг по borrowBalanceStored (без процентов с прошлого accrueInterest рынка),
а liquidateBorrow сначала начисляет проценты рынка долга и рынка залога. Значит, «ликвидируема» по факту =
  (liquidity − shortfall) − Σ_рынки долга (borrowBalanceCurrent − borrowBalanceStored) × цена  < 0
(приближение: рост курса mToken залога не учтён — он чуть отодвигает переход, т. е. оценка b0 сверху по раннести).
Для событий классов «Δ0 раунд не менялся», «Δ1», «Δ2–299», «Δ300+» из mw_check: новый b0' (тот же поиск: линейно 8,
затем удвоение до 48 ч + бинарный), Δ' = N − b0'; кэш рынка залога в N−1 против изъятого.
Свободная доля для флеш-бота = события с Δ' ≥ 2 и кэшем залога ≥ изъятого (иначе mToken не выкупить без капитала).

    python ms_mw_check2.py <run_dir> [url,url]
"""
import gzip
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, S  # noqa: E402

RUN = sys.argv[1]
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["8453"]
c = Chain(8453, cfg, lambda m: None)
c.call_nodes = (sys.argv[2] if len(sys.argv) > 2 else
                "https://mainnet.base.org,https://base.drpc.org,https://base-mainnet.public.blastapi.io").split(",")
c.gap = 0.15
CMP = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
ORA = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"
MAXB = int(48 * 3600 / 2)


def call(to, data, b):
    return c.rpc("eth_call", [{"to": to, "data": data}, hex(b)], tries=6, timeout=20)


def w(r, i):
    return int(r[2 + 64 * i: 66 + 64 * i], 16)


def p32(a):
    return a[2:].lower().rjust(64, "0")


def assets_in(user, b):
    r = call(CMP, S("getAssetsIn(address)") + p32(user), b)
    n = w(r, 1)
    return ["0x" + r[2 + 64 * (2 + i) + 24: 2 + 64 * (3 + i)] for i in range(n)]


class St:
    def __init__(self, e):
        self.e, self.memo, self.mk = e, {}, None

    def net(self, b):
        """(ликвидируема с процентами, net USD, ликвидируема по stored)."""
        if b in self.memo:
            return self.memo[b]
        u = self.e["borrower"]
        r = call(CMP, S("getAccountLiquidity(address)") + p32(u), b)
        liq, sf = w(r, 1), w(r, 2)
        if self.mk is None:
            self.mk = assets_in(u, b)
        extra = 0
        for m in self.mk:
            st_ = w(call(m, S("borrowBalanceStored(address)") + p32(u), b), 0)
            if not st_:
                continue
            cur = w(call(m, S("borrowBalanceCurrent(address)") + p32(u), b), 0)
            if cur > st_:
                px = w(call(ORA, S("getUnderlyingPrice(address)") + p32(m), b), 0)
                extra += (cur - st_) * px // 10 ** 18
        net = (liq - sf - extra) / 1e18
        self.memo[b] = (net < 0, net, sf > 0)
        return self.memo[b]


def b0_accr(s, N):
    if not s.net(N - 1)[0]:
        return N, 0
    good = N - 1
    for k in range(2, 9):
        if not s.net(N - k)[0]:
            return good, 0
        good = N - k
    step, bad = 8, None
    while step <= MAXB:
        b = N - 1 - step
        if not s.net(b)[0]:
            bad = b
            break
        good, step = b, step * 2
    if bad is None:
        return good, 1
    while good - bad > 1:
        mid = (good + bad) // 2
        if s.net(mid)[0]:
            good = mid
        else:
            bad = mid
    return good, 0


ev = {e["tx"]: e for e in json.load(gzip.open("/home/ubuntu/research/ms/out/8453.json.gz"))["events"]
      if e["protocol"] == "compound_v2"}
chk = json.load(gzip.open(RUN + "/mw_check.json.gz"))
todo = [r for r in chk if not r["cls"].startswith("Δ0: победитель через") and not r["cls"].startswith("Δ0: цену отпустило")]
LONG = 300                                              # Δ ≥ 300 по stored: b0 с процентами только раньше — не ищем, только кэш


def one(r):
    e = ev[r["tx"]]
    N = r["block"]
    try:
        s = St(e)
        if r["dblk"] >= LONG:
            b0, beyond = r["block"] - r["dblk"], r["beyond"]
        else:
            b0, beyond = b0_accr(s, N)
        cash = w(call(e["market2"], S("getCash()"), N - 1), 0)
        r.update(b0a=b0, da=N - b0, beyond_a=beyond, cash=cash, seized=int(e["coll_raw"]), cash_ok=cash >= int(e["coll_raw"]),
                 net_n1=s.net(N - 1)[1])
    except Exception as ex:                             # noqa: BLE001
        r["err2"] = str(ex)[:120]
    return r


res = []
with ThreadPoolExecutor(3) as ex:
    for i, r in enumerate(ex.map(one, todo)):
        res.append(r)
        if i % 10 == 0:
            print(f"{i}/{len(todo)} calls={c.stats['calls']}", file=sys.stderr, flush=True)
ok = [r for r in res if "err2" not in r]
P = sum(r["pp"] for r in chk)
print(f"Moonwell Base — b0 с процентами и кэш залога: событий {len(ok)} (ошибок {len(res) - len(ok)}) из {len(chk)}, "
      f"премия всех событий ${P:,.0f}\n")
agg = defaultdict(lambda: [0, 0.0])
for r in ok:
    da = r["da"]
    k = ("Δ'0" if da == 0 else "Δ'1" if da == 1 else "Δ'2–29" if da < 30 else "Δ'30–299" if da < 300 else "Δ'300+")
    k += " · кэш залога есть" if r["cash_ok"] else " · кэша залога НЕТ"
    agg[(r["cls"].split(":")[0].split(" (")[0], k)][0] += 1
    agg[(r["cls"].split(":")[0].split(" (")[0], k)][1] += r["pp"]
print(f"{'было (R1 по stored)':16s} {'стало (с процентами) · выкуп залога':40s} {'соб':>4s} {'премия':>9s} {'доля':>6s}")
for (a, b), (n, pp) in sorted(agg.items(), key=lambda kv: (kv[0][0], -kv[1][1])):
    print(f"{a:16s} {b:40s} {n:4d} ${pp:8,.0f} {pp / P:6.1%}")
free = [r for r in ok if r["da"] >= 2 and r["cash_ok"]]
free1 = [r for r in ok if r["da"] >= 1 and r["cash_ok"]]
print(f"\nсвободно флеш-боту (Δ' ≥ 2, кэш есть): {len(free)} событий ${sum(r['pp'] for r in free):,.0f} = "
      f"{sum(r['pp'] for r in free) / P:.1%} премии; с Δ' = 1 (гонка в N+1): ${sum(r['pp'] for r in free1):,.0f}")
noc = [r for r in ok if not r["cash_ok"]]
print(f"залог без кэша (только с капиталом и ожиданием): {len(noc)} событий ${sum(r['pp'] for r in noc):,.0f}")
print("\nкрупные (≥ $100):")
for r in sorted(ok, key=lambda r: -r["pp"]):
    if r["pp"] < 100:
        break
    print(f"  ${r['pp']:6,.0f} {r['cls'][:26]:26s} Δ {r['dblk']:>5} → Δ' {r['da']:>6}{' >48ч' if r['beyond_a'] else ''}  "
          f"{r['coll']}/{r['debt']}  кэш {'есть' if r['cash_ok'] else 'НЕТ'}  net(N−1) ${r['net_n1']:,.2f}")
json.dump(res, gzip.open(RUN + "/mw_check2.json.gz", "wt"))
