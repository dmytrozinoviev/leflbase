#!/usr/bin/env python3
"""R2 W1 С6 — профиль устойчивых арб-операторов Base «до Denim» по флешблокам (запись c6_fb.py) + квитанциям.

Для каждого оператора (`c6_operators.py` → `c6_operators.json`: 13 устойчивых H2 + новые лидеры S8, контракты сгруппированы
по общим ключам) по блокам выборки:
  - tx на его контракты, а также арбы и ревёрты его ключей на НОВЫЕ контракты (переезд — отдельной строкой «новые контракты»): арб (как S8: parse_block из s8_daily), ревёрт (status 0), «пусто» (успех без арба);
  - ключи, tip p50/p90 арбов и ревёртов, газ;
  - номер флешблока tx (по transactionIndex и числу tx в кадрах) и место в кадре (доля от начала);
  - цель арба: ближайшая предыдущая чужая tx того же блока с общим пулом (до 30 tx назад) → разрыв в tx и
    во флешблоках: 0 = тот же флешблок, 1 = следующий (≈200 мс реакции), ≥ 2; «нет цели» — арб по состоянию.
По всем арбам рынка — та же раскладка разрыва (строка «рынок»). После Denim аналог — br/br1 в s8_daily.

Блок берётся, только если кадры 0…k одного payload без пропусков и сумма tx кадров = числу квитанций.

    python c6_profile.py --fb-dir ~/research/data/w1_c6/fb --hours 24 [--stride 20] [--out DIR]
"""
import argparse
import collections
import concurrent.futures as cf
import glob
import gzip
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from s8_daily import CHAINS, NOT_SEARCHER, Rpc, log, parse_block, pct  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OPS = os.path.join(HERE, "c6_operators.json")
BACK = 30                        # цель — не дальше 30 tx назад в том же блоке
BACKRUNNERS_H2 = {"0x63fa8fe5", "0xd80a10c8", "0x341c9f82", "0x9ebd126f", "0xb426d2f1"}   # H2 §4 п.3: молодые бэкранеры


def load_frames(fb_dir, t0_ms, t1_ms):
    """→ {блок: [tx в кадре 0, 1, …]} для полных блоков, кадр 0 которых принят в [t0, t1)."""
    fr = collections.defaultdict(list)
    for fn in sorted(glob.glob(f"{fb_dir}/fb_*.jsonl*")):
        op = gzip.open if fn.endswith(".gz") else open
        with op(fn, "rt") as fi:
            for ln in fi:
                try:
                    b, i, n, g, t, p = json.loads(ln)
                except ValueError:
                    continue                                  # недописанная строка открытого часа
                if t0_ms - 60_000 <= t < t1_ms + 60_000:
                    fr[b].append((i, n, p, t))
    out, bad, ts0 = {}, 0, []
    for b, xs in fr.items():
        xs.sort()
        if not t0_ms <= xs[0][3] < t1_ms:                      # блок — по времени кадра 0, кадры — все
            continue
        idx = [i for i, *_ in xs]
        if idx != list(range(len(idx))) or len({p for _, _, p, _ in xs}) != 1:
            bad += 1
            continue
        out[b] = [n for _, n, _, _ in xs]
        ts0.append(xs[0][3])
    span = (max(ts0) - min(ts0)) / 1000 + 2 if ts0 else 0     # фактическое покрытие записи, с
    return out, bad, span


def fb_of(counts):
    """→ список: transactionIndex → (номер кадра, позиция в кадре 0…1)."""
    m = []
    for k, n in enumerate(counts):
        m += [(k, j / max(1, n - 1)) for j in range(n)]
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fb-dir", default=os.path.expanduser("~/research/data/w1_c6/fb"))
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--stride", type=int, default=20, help="каждый N-й полный блок (как S8: 5%%)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default="", help="куда положить profile.json и rows.jsonl.gz")
    a = ap.parse_args()

    ops = {o["op"]: o for o in json.load(open(OPS))["ops"]}
    con2op = {c: o["op"] for o in ops.values() for c in o["contracts"]}
    key2op = {}
    for o in ops.values():
        for k in o["keys"]:
            key2op.setdefault(k, o["op"])
    newc = collections.defaultdict(collections.Counter)    # оператор → новый контракт → tx в выборке
    t1 = int(time.time() * 1000) - 60_000                    # последняя минута — кадры могут быть не дописаны
    t0 = t1 - int(a.hours * 3600_000)
    frames, bad, span = load_frames(a.fb_dir, t0, t1)
    blocks = sorted(frames)[::a.stride]
    log(f"полных блоков {len(frames)}, неполных {bad}, в выборке {len(blocks)}")
    if not blocks:
        print("нет полных блоков в окне — проба c6_fb ещё не записала данных")
        return

    rpc = Rpc(CHAINS["base"]["rpc"])
    rows, n_ok, n_mismatch = [], 0, 0

    def job(b):
        recs = rpc("eth_getBlockReceipts", [hex(b)])
        return b, recs

    with cf.ThreadPoolExecutor(a.workers) as ex:
        for n, (b, recs) in enumerate(ex.map(job, blocks), 1):
            if recs is None:
                continue
            counts = frames[b]
            if sum(counts) != len(recs):
                n_mismatch += 1
                if n_mismatch <= 5:
                    log(f"расхождение: блок {b} кадров {len(counts)} tx в кадрах {sum(counts)} квитанций {len(recs)}")
                continue
            n_ok += 1
            fmap = fb_of(counts)
            out, _, pools = parse_block("base", b, recs)
            kind = {r["i"]: r["k"] for r in out}
            arbs_at = {r["i"]: r["t"] for r in out if r["k"] == "arb"}
            for r in out:
                to = r["t"]
                op = con2op.get(to, "")
                if not op and r["f"] in key2op and to not in NOT_SEARCHER and (r["k"] == "arb" or r["s"] == 0):
                    op = key2op[r["f"]]
                    newc[op][to] += 1
                if not op and r["k"] != "arb":
                    continue
                fb, pos = fmap[r["i"]]
                row = {"b": b, "i": r["i"], "fb": fb, "pos": round(pos, 3), "op": op, "f": r["f"],
                       "t": to, "k": r["k"], "s": r["s"], "pf": r["pf"], "g": r["g"], "nfb": len(counts),
                       "nt": len(recs)}
                if r["k"] == "arb":               # цель — чужая НЕ-арб tx с общим пулом; арбы конкурентов между — «ca»
                    mine, me = pools[r["i"]][0], {r["f"], to}
                    ca = 0
                    for j in range(r["i"] - 1, max(-1, r["i"] - 1 - BACK), -1):
                        if j in pools and (pools[j][0] & mine) and not (pools[j][1] & me):
                            if kind.get(j) == "arb" or arbs_at.get(j) in con2op:
                                ca += 1
                                continue
                            row["tj"], row["tfb"], row["ca"] = j, fmap[j][0], ca
                            break
                rows.append(row)
            if n % 200 == 0:
                log(f"{n}/{len(blocks)} блоков, сверено {n_ok}, расхождений {n_mismatch}, RPC ошибок {dict(rpc.err)}")

    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with gzip.open(f"{a.out}/rows.jsonl.gz", "wt") as fo:
            for r in rows:
                fo.write(json.dumps(r, separators=(",", ":")) + "\n")

    def gap_cls(r):
        if "tj" not in r:
            return "нет"
        d = r["fb"] - r["tfb"]
        return "0" if d == 0 else "1" if d == 1 else "2+"

    def prof(rs):
        arb = [r for r in rs if r["k"] == "arb"]
        rev = [r for r in rs if r["s"] == 0]
        gaps = collections.Counter(gap_cls(r) for r in arb)
        tg = [r for r in arb if "tj" in r]
        na = max(1, len(arb))
        return {
            "tx": len(rs), "arb": len(arb), "rev": len(rev), "noop": len(rs) - len(arb) - len(rev),
            "keys": len({r["f"] for r in rs}),
            "pf_arb50": pct([r["pf"] for r in arb], .5), "pf_arb90": pct([r["pf"] for r in arb], .9),
            "pf_rev50": pct([r["pf"] for r in rev], .5),
            "gap0": gaps["0"] / na, "gap1": gaps["1"] / na, "gap2": gaps["2+"] / na, "no_target": gaps["нет"] / na,
            "dtx50": pct([r["i"] - r["tj"] for r in tg], .5),
            "ca_any": sum(r["ca"] > 0 for r in tg) / max(1, len(tg)),
            "fb50": pct([r["fb"] for r in arb], .5), "pos50": pct([r["pos"] for r in arb], .5),
            "fb_rev50": pct([r["fb"] for r in rev], .5),
        }

    by = collections.defaultdict(list)
    for r in rows:
        if r["op"]:
            by[r["op"]].append(r)
    market = [r for r in rows if r["k"] == "arb" and r["t"] not in NOT_SEARCHER]
    res = {"window_h": a.hours, "span_h": round(span / 3600, 2), "blocks": len(blocks), "ok": n_ok, "mismatch": n_mismatch, "incomplete": bad,
           "market": prof(market), "ops": {}, "new_contracts": {k: dict(v) for k, v in newc.items()}}
    for nm, o in ops.items():
        res["ops"][nm] = prof(by.get(nm, [])) | {"type": o["type"], "net_recent": o["net_recent"],
                                                 "share_new": sum(newc[nm].values()) / max(1, len(by.get(nm, [])))}
    if a.out:
        json.dump(res, open(f"{a.out}/profile.json", "w"), indent=1)

    k = a.stride
    P = print
    P(f"С6 профиль «до Denim»: окно {a.hours:g} ч (запись покрывает {span / 3600:.2f} ч), блоков {len(blocks)} (каждый {k}-й полный), сверено {n_ok}, "
      f"расхождение кадров/квитанций {n_mismatch}, неполных блоков в записи {bad}")
    P("разрыв = номер флешблока арба − номер флешблока цели (ближайшая чужая не-арб tx с общим пулом выше в блоке); "
      "0 — тот же кадр, 1 — следующий (≈200 мс); «перед нами арб» — доля, где между целью и арбом есть чужой арб того же пула")
    P("")
    P("оператор     тип  $/сут(S8) | арб/сут ревёрт/сут пусто/сут | ключей | tip арб p50/p90 · ревёрт p50 | "
      "разрыв 0 / 1 / 2+ / без цели | Δtx p50 · перед нами арб | кадр p50 · место | кадр ревёрта")
    for addr, o in [("рынок", res["market"])] + list(res["ops"].items()):
        nm = addr if addr == "рынок" else addr + ("*" if addr in BACKRUNNERS_H2 else " ")
        usd = "" if addr == "рынок" else f"{o['type'][:4]} {o['net_recent']:>5.0f}"
        day = k * 86400 / max(1, span)
        P(f"{nm:<12} {usd:>10} | {o['arb'] * day:>6.0f} {o['rev'] * day:>8.0f} {o['noop'] * day:>9.0f} | {o['keys']:>4} | "
          f"{o['pf_arb50']:.4f}/{o['pf_arb90']:.3f} · {o['pf_rev50']:.4f} | "
          f"{o['gap0']:.0%} / {o['gap1']:.0%} / {o['gap2']:.0%} / {o['no_target']:.0%} | {o['dtx50']} · {o['ca_any']:.0%} | "
          f"{o['fb50']} · {o['pos50']:.2f} | {o['fb_rev50']}")
    P("")
    for nm, cs in res["new_contracts"].items():
        P(f"новые контракты {nm}: " + ", ".join(f"{c[:10]} ×{n}" for c, n in sorted(cs.items(), key=lambda x: -x[1])[:5]))
    P("* — молодые бэкранеры H2 (первые для С7–С8). $/сут — S8, среднее последних 5 дней до сборки списка. "
      "Счёт в сутки = выборка × шаг. Ключей — увиденных в выборке.")


if __name__ == "__main__":
    main()
