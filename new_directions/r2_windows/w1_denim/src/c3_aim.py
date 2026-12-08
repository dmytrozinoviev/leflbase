"""R2 W1 С3 §11 — E4 «прицел»: Base Sepolia, отправка как у le-base после Denim (сдвиги 01.11 −0.30/−0.28).

Движок не смотрит на «последний увиденный блок»: он знает N* заранее и шлёт в t_send = ts(N*) + offset, где ts(N*) —
`base_time`: якорь (timestampMs одного блока) + 200 мс × (N* − n0), по стенным часам (NTP). Здесь так же:
  якорь — первый заголовок с timestampMs (один раз, не обновляется — проверяем и сетку цепи, и свои часы);
  цикл: на новый заголовок n выбираем N* = n + K (K 3–5), offset из OFFSETS, путь из PATHS по кругу;
  подпись заранее, отправка в ts_pred(N*) + offset, квитанция → d = блок − N* (−1 рано, 0 цель, +1 поздно).
Пути: seq (sepolia-sequencer.base.org, как 1-я волна движка) — половина, base/publicnode — по четверти.
Пишет aim.jsonl.gz; `report DIR` — таблица offset × {−1, 0, +1, +2+, нет}, по путям, сверка ts_pred с цепью.

  run --keys K --out DIR --server S --minutes 40 [--min-eth 0.001]
  report DIR
"""
import argparse
import asyncio
import collections
import gzip
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from c3_heads import WS, now_ms, send_tg  # noqa: E402
from c3_inclusion import Runner  # noqa: E402

OFFSETS = [-0.20, -0.24, -0.26, -0.28, -0.30, -0.32, -0.34, -0.38, -0.42, -0.46]
# seq — прямой секвенсер Sepolia (аналог mainnet-sequencer.base.org — 1-я волна le-base; только sendRaw, чтение 403);
# 01.11 v2: половина tx через него, остальное base/publicnode для сравнения.
SEQ_HOST = "sepolia-sequencer.base.org"
PATHS = ["seq", "base", "seq", "publicnode"]
PATHS_REP = ["seq", "base", "publicnode"]
TIP = 2_000_000
STEP = 200


class Aim(Runner):
    def __init__(self, a):
        super().__init__(a)
        self.out.close()
        from c3_heads import Out
        self.out = Out(os.path.join(a.out, "aim.jsonl.gz"))
        self.anchor = None                 # (n0, ts0)
        from c3_inclusion import Conn
        self.conns["seq"] = Conn(SEQ_HOST)
        self.ep_err["seq"] = 0

    def eps(self):
        return [ep for ep in self.conns if self.ep_err.get(ep, 0) < 30]

    def ts_pred(self, n):
        n0, ts0 = self.anchor
        return ts0 + STEP * (n - n0)

    async def cycle(self, i):
        n, ts, rx, prov = await self.wait_head()
        if self.anchor is None:
            if ts is None or n not in self.ts:
                return
            self.anchor = (n, self.ts[n])
            print(f"anchor n0={n} ts0={self.ts[n]}", file=sys.stderr)
        k = random.choice((3, 4, 5))
        nstar = n + k
        off = random.choice(OFFSETS)
        ep = PATHS[i % len(PATHS)] if PATHS[i % len(PATHS)] in self.eps() else "publicnode"
        t_send = self.ts_pred(nstar) + off * 1000
        if t_send < now_ms() + 15:          # не успеваем подписать/дождаться — пропуск, не искажаем ячейку
            return
        raw, h = self.sign("A", TIP)
        self.nonce["A"] += 1
        row = {"exp": "e4", "role": "A", "role_key": "A", "ep": ep, "n": n, "ts_n": ts, "rx_n": round(rx, 2),
               "head_p": prov, "tip": TIP, "hash": h, "raw": raw, "nstar": nstar, "k": k, "off": off,
               "ts_pred": t_send - off * 1000, "t_target": t_send}
        await self.fire([row])

    async def run(self):
        A = self.acct["A"].address
        b = await asyncio.to_thread(self.bal, A)
        if b is None or b < self.a.min_eth:
            print(f"мало баланса A {b}", file=sys.stderr)
            sys.exit(2)
        await asyncio.to_thread(self.sync_nonce, "A")
        tasks = [asyncio.create_task(self.heads(p, u)) for p, u in WS.items()] + [asyncio.create_task(self.keepalive())]
        send_tg(f"🎯 [c3] {self.a.server}: E4 прицел стартовал ({self.a.minutes} мин), A {b:.4f} ETH, "
                f"offsets {OFFSETS[0]}…{OFFSETS[-1]}")
        t_end = time.time() + self.a.minutes * 60
        i = 0
        while time.time() < t_end:
            try:
                await self.cycle(i)
            except Exception as e:
                print(f"cycle err {type(e).__name__} {str(e)[:150]}", file=sys.stderr)
                await asyncio.to_thread(self.sync_nonce, "A")
                await asyncio.sleep(1)
            i += 1
            if i % 100 == 0:
                self.out.f.flush()
        for t in tasks:
            t.cancel()
        self.out.close()
        json.dump({"ep_err": self.ep_err, "bal_A_end": self.bal(A), "anchor": self.anchor},
                  open(os.path.join(self.a.out, "stats_aim.json"), "w"))


def pct(x, n):
    return f"{100 * x / n:.0f}%" if n else "—"


def report(d):
    rows = [json.loads(l) for l in gzip.open(os.path.join(d, "aim.jsonl.gz"), "rt")]
    rows = [r for r in rows if r.get("exp") == "e4"]
    meta = json.load(open(os.path.join(d, "stats_aim.json"))) if os.path.exists(os.path.join(d, "stats_aim.json")) else {}
    srv = json.load(open(os.path.join(d, "meta_aim.json"))).get("server", "?") if os.path.exists(os.path.join(d, "meta_aim.json")) else "?"
    ok = [r for r in rows if r.get("blk")]
    print(f"## {srv} — E4 прицел: tx {len(rows)}, включено {len(ok)}; якорь {meta.get('anchor')}")
    # сетка: ts_pred(N*) против цепи
    mis = [r["blk_ts"] - (r["ts_pred"] + STEP * (r["blk"] - r["nstar"])) for r in ok if r.get("blk_ts")]
    bad = sum(1 for m in mis if abs(m) > 0.5)
    print(f"Сетка 200 мс от якоря: расхождений ts_pred с цепью {bad}/{len(mis)}"
          + (f" (пример {sorted(mis, key=abs)[-1]:+.0f} мс)" if bad else ""))
    lag = sorted(r["send"] - r["ts_pred"] - r["off"] * 1000 for r in rows if r.get("send"))
    if lag:
        print(f"Отставание отправки от плана: p50 {lag[len(lag) // 2]:.1f} мс, p99 {lag[int(len(lag) * .99)]:.1f} мс")
    print("\n**По сдвигу** (d = блок включения − N*; −1 рано, 0 цель, +1 поздно):")
    print("| offset, с | tx | −1 (рано) | 0 (цель) | +1 (поздно) | +2+ | нет |")
    print("|---|---|---|---|---|---|---|")
    by = collections.defaultdict(list)
    for r in rows:
        by[r["off"]].append(r)
    for off in sorted(by, reverse=True):
        rr = by[off]
        c = collections.Counter()
        for r in rr:
            if not r.get("blk"):
                c["none"] += 1
            else:
                dd = r["blk"] - r["nstar"]
                c["-1" if dd <= -1 else "0" if dd == 0 else "+1" if dd == 1 else "+2"] += 1
        n = len(rr)
        mark = " ◀" if off in (-0.30, -0.28) else ""
        print(f"| {off:+.2f}{mark} | {n} | {pct(c['-1'], n)} | **{pct(c['0'], n)}** | {pct(c['+1'], n)} | "
              f"{pct(c['+2'], n)} | {pct(c['none'], n)} |")
    print("\n**В цель по путям** (offset −0.30 / −0.28 / все):")
    for ep in PATHS_REP:
        parts = []
        for sel in ((-0.30,), (-0.28,), None):
            rr = [r for r in rows if r["ep"] == ep and (sel is None or r["off"] in sel)]
            hit = sum(1 for r in rr if r.get("blk") == r["nstar"])
            parts.append(f"{pct(hit, len(rr))} ({len(rr)})")
        resp = sorted(r["resp"] for r in rows if r["ep"] == ep and r.get("resp"))
        print(f"- {ep}: " + " / ".join(parts) + (f"; ответ p50 {resp[len(resp) // 2]:.0f} мс" if resp else ""))
    print(f"\nОшибки путей: {meta.get('ep_err')}; остаток A {meta.get('bal_A_end')}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "report"])
    ap.add_argument("dir", nargs="?")
    ap.add_argument("--keys")
    ap.add_argument("--out")
    ap.add_argument("--server")
    ap.add_argument("--minutes", type=float, default=40)
    ap.add_argument("--min-eth", type=float, default=0.001)
    ap.add_argument("--wait-h", type=float, default=0)
    ap.add_argument("--fund", nargs="*", default=[])
    ap.add_argument("--hours", type=float, default=0)
    a = ap.parse_args()
    if a.cmd == "report":
        report(a.dir)
    else:
        os.makedirs(a.out, exist_ok=True)
        json.dump({"server": a.server, "mode": "aim", "start": time.strftime("%FT%TZ", time.gmtime()),
                   "minutes": a.minutes}, open(os.path.join(a.out, "meta_aim.json"), "w"))
        asyncio.run(Aim(a).run())
