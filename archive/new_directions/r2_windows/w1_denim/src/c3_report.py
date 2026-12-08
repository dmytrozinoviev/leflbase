"""R2 W1 С3 — разбор проб Sepolia (c3_heads.py, c3_inclusion.py). Один или несколько каталогов прогонов (сервер — из meta).

  python c3_report.py DIR [DIR …]

Задержка = приём − timestampMs блока (ts берём у любого провайдера, который его отдаёт; tenderly не отдаёт).
Порядок по tip: нарушение — tx j другого отправителя с tip больше, чем у tx i < j, при том что j была «доступна»
(предыдущая tx её отправителя в блоке стоит раньше i): так очередь нонсов одного отправителя не считается нарушением.
"""
import glob
import gzip
import json
import os
import sys
from collections import defaultdict


def rd(path):
    if not os.path.exists(path):
        return []
    out = []
    with gzip.open(path, "rt") as f:
        try:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass        # оборванная последняя строка
        except EOFError:
            pass                # незакрытый gzip живого прогона: нет маркера конца потока
    return out


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def fmt(v, d=0):
    return "—" if v is None else f"{v:.{d}f}"


def server_of(d):
    for m in glob.glob(os.path.join(d, "meta_*.json")):
        return json.load(open(m)).get("server", os.path.basename(d))
    return os.path.basename(d)


def heads_report(d, lines):
    hs = rd(os.path.join(d, "heads.jsonl.gz"))
    if not hs:
        return None
    ts = {}
    for h in hs:
        if h.get("ts"):
            ts[h["n"]] = h["ts"]
    by = defaultdict(dict)                     # prov → n → rx (первый)
    e429 = defaultdict(int)
    for h in hs:
        if "e" in h:
            e429[h["p"]] += 1
            continue
        by[h["p"]].setdefault(h["n"], h["rx"])
    allN = sorted(ts)
    if not allN:
        return None
    n0, n1 = allN[0] + 50, allN[-1] - 50        # без краёв прогона
    span = n1 - n0 + 1
    hours = (ts[allN[-1]] - ts[allN[0]]) / 3.6e6
    lines.append(f"## {server_of(d)} — newHeads, блоки {n0}…{n1} ({span} шт, {hours:.1f} ч)")
    lines.append("| провайдер | блоков | пропуск | p10 | p50 | p90 | p99 | первым |")
    lines.append("|---|---|---|---|---|---|---|---|")
    ws = [p for p in by if p != "base_http"]
    first = defaultdict(int)
    for n in range(n0, n1 + 1):
        c = [(by[p][n], p) for p in ws if n in by[p]]
        if c:
            first[min(c)[1]] += 1
    res = {}
    for p in sorted(by):
        lag = [by[p][n] - ts[n] for n in range(n0, n1 + 1) if n in by[p] and n in ts]
        got = sum(1 for n in range(n0, n1 + 1) if n in by[p])
        res[p] = pct(lag, 0.5)
        extra = f" (429: {e429[p]})" if e429.get(p) else ""
        lines.append(f"| {p}{extra} | {got} | {100 * (1 - got / span):.2f}% | {fmt(pct(lag, .1))} | {fmt(pct(lag, .5))} | "
                     f"{fmt(pct(lag, .9))} | {fmt(pct(lag, .99))} | {100 * first[p] / span:.0f}% |" if p != "base_http" else
                     f"| {p} (опрос 100 мс){extra} | {got} | {100 * (1 - got / span):.2f}% | {fmt(pct(lag, .1))} | "
                     f"{fmt(pct(lag, .5))} | {fmt(pct(lag, .9))} | {fmt(pct(lag, .99))} | — |")
    best = [min(by[p][n] for p in ws if n in by[p]) - ts[n] for n in range(n0, n1 + 1)
            if n in ts and any(n in by[p] for p in ws)]
    lines.append(f"| **лучший из WS** | | | {fmt(pct(best, .1))} | **{fmt(pct(best, .5))}** | {fmt(pct(best, .9))} | "
                 f"{fmt(pct(best, .99))} | |")
    gaps = [ts[allN[i + 1]] - ts[allN[i]] for i in range(len(allN) - 1) if allN[i + 1] == allN[i] + 1]
    lines.append(f"Шаг timestampMs: p50 {fmt(pct(gaps, .5))} мс, мин {fmt(min(gaps) if gaps else None)}, "
                 f"макс {fmt(max(gaps) if gaps else None)}; ≠200 мс — {sum(g != 200 for g in gaps)} из {len(gaps)}")
    st = os.path.join(d, "stats_heads.json")
    if os.path.exists(st):
        lines.append(f"Переподключения: {json.load(open(st)).get('reconnect')}")
    lines.append("")
    return ts


def body_report(d, ts, lines):
    od = rd(os.path.join(d, "order.jsonl.gz"))
    if not od:
        return
    lat = [o["rxb"] - o["ts"] for o in od if o.get("ts")]
    rq = [o["rq"] for o in od]
    att = sum(1 for o in od if o["att"] > 0)
    lines.append(f"**Тело блока** (eth_getBlockByNumber(n,true) по WS publicnode сразу по первому заголовку): готово через "
                 f"p50 {fmt(pct(lat, .5))} / p90 {fmt(pct(lat, .9))} мс от timestampMs; запрос p50 {fmt(pct(rq, .5))} мс; "
                 f"повтор (null) в {100 * att / len(od):.1f}% блоков")
    # порядок по tip
    n2 = ndist = viol_blocks = viol_pairs = ties = tie_blocks = 0
    usr, gl, gu = [], [], []
    tipcnt = defaultdict(int)
    examples = []
    for o in od:
        tx = o["tx"]
        usr.append(len(tx))
        gl.append(o["gl"])
        gu.append(o["gu"])
        for t in tx:
            tipcnt[t[4]] += 1
        senders = {t[1] for t in tx}
        if len(senders) < 2:
            continue
        n2 += 1
        if len({t[4] for t in tx}) > 1:
            ndist += 1
        prev = {}
        avail = []
        for j, t in enumerate(tx):
            avail.append(prev.get(t[1], -1))
            prev[t[1]] = j
        v = 0
        for j, t in enumerate(tx):
            for i in range(avail[j] + 1, j):
                if tx[i][1] != t[1] and tx[i][4] < t[4]:
                    v += 1
                    if len(examples) < 5:
                        examples.append((o["n"], i, tx[i][4], j, t[4]))
                    break
        tb = any(tx[i][4] == tx[i + 1][4] and tx[i][1] != tx[i + 1][1] for i in range(len(tx) - 1))
        ties += tb
        if v:
            viol_blocks += 1
            viol_pairs += v
    top = sorted(tipcnt.items(), key=lambda x: -x[1])[:5]
    tot = sum(tipcnt.values())
    lines.append(f"**Порядок по tip:** блоков {len(od)}, user-tx на блок p50 {pct(usr, .5)} / p90 {pct(usr, .9)} / макс "
                 f"{max(usr)}; gasLimit {pct(gl, .5) / 1e6:.0f}M, gasUsed p50 {pct(gu, .5) / 1e6:.1f}M / макс {max(gu) / 1e6:.1f}M")
    lines.append(f"- блоков с ≥ 2 отправителями: {n2}; из них с разными tip: {ndist}; с ничьей соседей разных отправителей: {ties}")
    lines.append(f"- **нарушений (больший tip позже доступной меньшей): {viol_blocks} блоков ({100 * viol_blocks / max(ndist, 1):.2f}% "
                 f"блоков с разными tip), {viol_pairs} tx**")
    if examples:
        lines.append(f"- примеры (блок, i, tip_i, j, tip_j): {examples}")
    lines.append(f"- tip, топ-5 (wei: доля tx): " + ", ".join(f"{k}: {100 * c / tot:.0f}%" for k, c in top))
    lines.append("")


def logs_report(d, ts, lines):
    lb = rd(os.path.join(d, "logs_blocks.jsonl.gz"))
    if not lb:
        return
    by = defaultdict(dict)
    for x in lb:
        e = by[x["p"]].get(x["n"])
        if e:                                   # блок порезан сбросом — склеиваем
            e["c"] += x["c"]
            e["rx0"] = min(e["rx0"], x["rx0"])
            e["rx1"] = max(e["rx1"], x["rx1"])
        else:
            by[x["p"]][x["n"]] = dict(x)
    blocks = sorted(set().union(*[set(v) for v in by.values()]))[50:-50]
    mx = {n: max(by[p][n]["c"] for p in by if n in by[p]) for n in blocks}
    lines.append(f"**logs** (подписка без фильтра, блоков с логами {len(blocks)}):")
    lines.append("| провайдер | блоков | логов от максимума | первый лог p50 | p90 | последний лог p50 | p90 |")
    lines.append("|---|---|---|---|---|---|---|")
    for p in sorted(by):
        got = [n for n in blocks if n in by[p]]
        c = sum(by[p][n]["c"] for n in got)
        f0 = [by[p][n]["rx0"] - ts[n] for n in got if n in ts]
        f1 = [by[p][n]["rx1"] - ts[n] for n in got if n in ts]
        lines.append(f"| {p} | {len(got)} | {100 * c / max(sum(mx.values()), 1):.1f}% | {fmt(pct(f0, .5))} | {fmt(pct(f0, .9))} | "
                     f"{fmt(pct(f1, .5))} | {fmt(pct(f1, .9))} |")
    lines.append("")


def incl_report(d, ts, lines):
    rows = rd(os.path.join(d, "incl.jsonl.gz"))
    if not rows:
        return
    srv = server_of(d)
    ok = [r for r in rows if r.get("blk")]
    lines.append(f"## {srv} — свои tx: отправлено {len(rows)}, включено {len(ok)}")
    # E1: отсечка — доля попаданий в N+1 по фазе отправки (от timestampMs блока N)
    e1 = [r for r in ok if r["exp"] == "e1"]
    if e1:
        lines.append("**E1 отсечка** (фаза = отправка − timestampMs(N), N — последний увиденный блок; «+k» = блок включения − N):")
        lines.append("| фаза, мс | tx | +1 | +2 | +3+ | путь→ts(блока вкл.) p50 |")
        lines.append("|---|---|---|---|---|---|")
        for lo in range(0, 400, 25):
            g = [r for r in e1 if lo <= r["ph"] < lo + 25]
            if not g:
                continue
            k = defaultdict(int)
            for r in g:
                k[min(r["blk"] - r["n"], 3)] += 1
            lead = [r["blk_ts"] - r["send"] for r in g if r.get("blk_ts")]
            lines.append(f"| {lo}–{lo + 25} | {len(g)} | {100 * k[1] / len(g):.0f}% | {100 * k[2] / len(g):.0f}% | "
                         f"{100 * k[3] / len(g):.0f}% | {fmt(pct(lead, .5))} |")
        lines.append("По пути отправки (все фазы): " + "; ".join(
            f"{ep}: +1 {100 * sum(1 for r in e1 if r['ep'] == ep and r['blk'] - r['n'] == 1) / max(1, sum(1 for r in e1 if r['ep'] == ep)):.0f}%"
            f" ({sum(1 for r in e1 if r['ep'] == ep)} tx, ответ p50 "
            f"{fmt(pct([r['resp'] for r in e1 if r['ep'] == ep], .5))} мс)" for ep in sorted({r['ep'] for r in e1})))
        # минимальный «запас» до ts блока включения — где реальная отсечка
        lead = [r["blk_ts"] - r["send"] for r in e1 if r.get("blk_ts")]
        lines.append(f"Запас «ts блока включения − отправка»: мин {fmt(min(lead) if lead else None)}, p1 {fmt(pct(lead, .01))}, "
                     f"p10 {fmt(pct(lead, .1))}, p50 {fmt(pct(lead, .5))} мс")
    # E2: пары — ранняя с малым tip, поздняя с большим
    pairs = defaultdict(dict)
    for r in rows:
        if r["exp"] in ("e2", "e3"):
            pairs[(r["exp"], r["pair"])][r["role"]] = r
    for exp, title in (("e2", "**E2 tip против времени прихода** (A — раньше, малый tip; B — через Δ мс, большой tip):"),
                       ("e3", "**E3 ничья** (A и B одинаковый tip; B через Δ мс):")):
        ps = [v for (e, _), v in pairs.items() if e == exp and "A" in v and "B" in v and v["A"].get("blk") and v["B"].get("blk")]
        if not ps:
            continue
        lines.append(title)
        lines.append("| Δ, мс | пар | один блок | в нём B раньше A | B в след. блоке | A в след. блоке |")
        lines.append("|---|---|---|---|---|---|")
        for dl in sorted({p["B"]["dl"] for p in ps}):
            g = [p for p in ps if p["B"]["dl"] == dl]
            same = [p for p in g if p["A"]["blk"] == p["B"]["blk"]]
            bfirst = sum(1 for p in same if p["B"]["idx"] < p["A"]["idx"])
            lines.append(f"| {dl} | {len(g)} | {len(same)} | {bfirst} ({100 * bfirst / max(len(same), 1):.0f}%) | "
                         f"{sum(1 for p in g if p['B']['blk'] > p['A']['blk'])} | {sum(1 for p in g if p['A']['blk'] > p['B']['blk'])} |")
    lines.append("")


def main(dirs):
    lines = []
    for d in dirs:
        ts = heads_report(d, lines) or {}
        body_report(d, ts, lines)
        logs_report(d, ts, lines)
        incl_report(d, ts, lines)
    print("\n".join(lines) if lines else "нет данных")


if __name__ == "__main__":
    main(sys.argv[1:])
