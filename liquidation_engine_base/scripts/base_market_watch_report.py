"""BR5 — разбор jsonl `base_market_watch.py` (только stdlib: раннер зовёт системный python3).

    python3 scripts/base_market_watch_report.py probe.jsonl

Первым блоком — то, ради чего отчёт: рынки Morpho ВНЕ периметра с открытыми ликвидациями (🆕 — впервые),
с типом фида оракула (DualAggregator = SVR: Atlas может держать, а может и нет — cbZEC). Дальше —
периметр (open / atlas / наши; ⚠️ «наших 0» — только по событиям после последнего деплоя, см. last_deploy),
протоколы × сегмент, ликвидаторы открытого сегмента, дни.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import sys
import time
from collections import defaultdict

# Последний деплой (26.10): каждый деплой le-base оставляет `backups/pre_<тег>_<YYYYMMDD_HHMMSS UTC>`. Открытое в
# периметре до него — уже разобрано (пролив 24.10 давал «⚠️ наших 0» всю следующую неделю), сверять — только после.
_PRE = re.compile(r"^pre_(.+)_(\d{8}_\d{6})$")


def last_deploy(backups: str, until_ts: int | None = None) -> tuple[str, int] | None:
    """(тег, unix ts UTC) самого позднего `pre_<тег>_<время>` не позже until_ts (голова скана: повторный разбор
    старой недели) или None (нет каталога — раннер не из /opt/le-base)."""
    try:
        names = os.listdir(backups)
    except OSError:
        return None
    best = None
    for n in names:
        m = _PRE.match(n)
        if m:
            ts = calendar.timegm(time.strptime(m.group(2), "%Y%m%d_%H%M%S"))
            if until_ts is not None and ts > until_ts:
                continue
            if best is None or ts > best[1]:
                best = (m.group(1), ts)
    return best


def head_ts(meta: dict) -> int | None:
    try:
        return calendar.timegm(time.strptime(meta["ts"], "%Y-%m-%d %H:%M UTC"))
    except (KeyError, ValueError):
        return None


def deploy_block(meta: dict, dep_ts: int) -> int | None:
    """Блок деплоя. С MW-DN (07.11) — по опорной точке Denim из meta (до — 2 с/блок, после — 0.2 с);
    старые jsonl без неё — по 2 с/блок от головы скана (meta.ts — время головы, минуты)."""
    if "fork_bn" in meta:
        fb, ft = meta["fork_bn"], meta["fork_ts"]
        return int(fb + (dep_ts - ft) / (0.2 if dep_ts >= ft else 2.0))
    ht = head_ts(meta)
    return None if ht is None else meta["head"] - max(0, ht - dep_ts) // 2


def days_back(e: dict, meta: dict) -> int:
    if "ts" in e and "head_ts" in meta:
        return int((meta["head_ts"] - e["ts"]) // 86400)
    return (meta.get("head", 0) - e["bn"]) * 2 // 86400


def main(path: str) -> None:
    evs, mkts, meta = [], {}, {}
    for line in open(path):
        r = json.loads(line)
        k = r.get("k")
        if k == "ev":
            evs.append(r)
        elif k == "mkt":
            mkts[r["id"]] = r
        elif k == "meta":
            meta = r
    days = meta.get("days")
    print(f"== Рынок ликвидаций Base, {days:g} сут до {meta.get('ts')} (блоки {meta.get('start')}–{meta.get('head')}): "
          f"событий {meta.get('events')}, RPC {meta.get('rpc_calls')} (сбоев {meta.get('rpc_failed')})")
    n_unk = sum(1 for e in evs if e["seg"] == "unknown")
    if n_unk:
        print(f"   ❓ tx не прочитана (сегмент не установлен, в open не входит): {n_unk}")
    if meta.get("unpriced"):
        print(f"   без цены (премия не посчитана): {meta['unpriced']}")

    # 1. Morpho вне периметра
    agg = defaultdict(lambda: {"open": [0, 0.0], "atlas": [0, 0.0], "ours": [0, 0.0], "unknown": [0, 0.0], "tips": []})
    for e in evs:
        if e["p"] == "morpho" and e.get("market") in mkts:
            a = agg[e["market"]][e["seg"]]
            a[0] += 1
            a[1] += e.get("prem_usd") or 0.0
            if e["seg"] == "open":
                agg[e["market"]]["tips"].append(e.get("tip_gwei") or 0.0)
    rows = sorted(agg.items(), key=lambda x: -x[1]["open"][1])
    rows = [(m, v) for m, v in rows if v["open"][0]]
    print(f"\n== 🎯 Morpho ВНЕ периметра с открытыми ликвидациями: {len(rows)} рынков, "
          f"${sum(v['open'][1] for _, v in rows):,.0f} открытой премии")
    for m, v in rows:
        mk = mkts[m]
        tips = sorted(v["tips"])
        ft = mk.get("feed_type") or "?"
        svr = " (SVR)" if "Dual" in ft else ""
        print(f"  {'🆕 ' if mk.get('new') else '   '}{mk['pair']:<18} open {v['open'][0]:3} ${v['open'][1]:>8,.0f}"
              f"  atlas {v['atlas'][0]:3} ${v['atlas'][1]:>7,.0f}  LLTV {mk['lltv']:.3f} бонус {mk['bonus']*100:.1f}%"
              f"  фид: {ft}{svr}  ставка мед {tips[len(tips)//2]:.3f} gwei  с {mk.get('first_seen')}")
        print(f"     market {m}  oracle {mk.get('oracle')}  feed {mk.get('feed')}")
    quiet_new = [m for m, mk in mkts.items() if mk.get("new") and not agg.get(m, {}).get("open", [0])[0]]
    if quiet_new:
        print(f"   🆕 вне периметра без открытых ликвидаций: "
              + ", ".join(mkts[m]["pair"] for m in quiet_new))

    # 2. периметр
    per = defaultdict(lambda: [0, 0.0])
    for e in evs:
        if e["p"] == "morpho" and e.get("in_perimeter"):
            per[e["seg"]][0] += 1
            per[e["seg"]][1] += e.get("prem_usd") or 0.0
    print("\n== Morpho В периметре: " + "   ".join(
        f"{s} {per[s][0]} ${per[s][1]:,.0f}" for s in ("open", "atlas", "ours")))
    dep = last_deploy(os.environ.get("MW_DEPLOY_BACKUPS", "backups"), head_ts(meta))
    warn_min = float(os.environ.get("MW_WARN_MIN_USD", "1"))       # пыль после деплоя не будит
    dep_bn = deploy_block(meta, dep[1]) if dep else None
    inper = [e for e in evs if e["p"] == "morpho" and e.get("in_perimeter")]
    if dep_bn is not None and dep_bn > (meta.get("start") or 0):
        before = [e for e in inper if e["bn"] < dep_bn]
        after = [e for e in inper if e["bn"] >= dep_bn]
        when = time.strftime("%d.%m %H:%M", time.gmtime(dep[1]))
        o_b = [e for e in before if e["seg"] == "open"]
        o_a = [e for e in after if e["seg"] == "open"]
        ours_a = [e for e in after if e["seg"] == "ours"]
        print(f"   до деплоя {dep[0]} {when} UTC (блок ~{dep_bn}): open {len(o_b)} "
              f"${sum(e.get('prem_usd') or 0 for e in o_b):,.0f} — разобрано, не сверять")
        print(f"   после: open {len(o_a)} ${sum(e.get('prem_usd') or 0 for e in o_a):,.0f}   "
              f"ours {len(ours_a)} ${sum(e.get('prem_usd') or 0 for e in ours_a):,.0f}")
        o_w = [e for e in o_a if (e.get("prem_usd") or 0) >= warn_min]
        if o_w and not ours_a:
            print(f"   ⚠️ после деплоя открытые в периметре ≥ ${warn_min:g} есть, наших — 0: сверить с missed_liquidations / логом")
            for e in sorted(o_w, key=lambda e: -(e.get("prem_usd") or 0))[:5]:
                print(f"      {e.get('pair', '?'):<16} ${e.get('prem_usd') or 0:>7,.0f}  блок {e['bn']}  to {e['to'][:10]}"
                      f"  ставка {e.get('tip_gwei') or 0:.3f} gwei  {e['tx']}")
    else:
        if dep is None:
            print("   (деплоя до конца скана в backups/ нет — сверять всю неделю)")
        if per["open"][0] and not per["ours"][0]:
            print("   ⚠️ открытые события в периметре есть, наших — 0: сверить с missed_liquidations / логом")

    # 3. протоколы × сегмент
    ps = defaultdict(lambda: [0, 0.0])
    for e in evs:
        ps[(e["p"], e["seg"])][0] += 1
        ps[(e["p"], e["seg"])][1] += e.get("prem_usd") or 0.0
    print("\n== протокол × сегмент: событий, премия $")
    for (p, s), v in sorted(ps.items(), key=lambda x: -x[1][1]):
        print(f"  {p:9} {s:6} {v[0]:5}  ${v[1]:>10,.0f}")

    # 3b. Moonwell по парам залог/долг (MW-DN 07.11: залог из cTokenCollateral события)
    mwp = defaultdict(lambda: [0, 0.0, 0, 0.0])
    for e in evs:
        if e["p"] == "moonwell" and e["seg"] != "unknown":
            x = mwp[e.get("pair", "?")]
            j = 0 if e["seg"] in ("open", "ours") else 2
            x[j] += 1
            x[j + 1] += e.get("prem_usd") or 0.0
    if mwp:
        print("\n== Moonwell по парам (залог/долг): open+ours / atlas, $")
        for pr, v in sorted(mwp.items(), key=lambda x: -(x[1][1] + x[1][3]))[:15]:
            print(f"  {pr:<18} {v[0]:4} ${v[1]:>8,.0f}   {v[2]:3} ${v[3]:>7,.0f}")

    # 4. ликвидаторы открытого сегмента
    lq = defaultdict(lambda: [0, 0.0, []])
    for e in evs:
        if e["seg"] == "open":
            x = lq[(e["to"][:10], e["p"])]
            x[0] += 1
            x[1] += e.get("prem_usd") or 0.0
            x[2].append(e.get("tip_gwei") or 0.0)
    print("\n== топ ликвидаторов открытого сегмента (tx.to)")
    for (to, p), v in sorted(lq.items(), key=lambda x: -x[1][1])[:10]:
        t = sorted(v[2])
        print(f"  {to} {p:9} {v[0]:4}  ${v[1]:>9,.0f}  ставка мед {t[len(t)//2]:.3f} / макс {t[-1]:.2f} gwei")

    # 5. дни
    dd = defaultdict(lambda: [0.0, 0.0])
    for e in evs:
        d = days_back(e, meta)
        if e["seg"] == "unknown":
            continue
        dd[d][1 if e["seg"] == "atlas" else 0] += e.get("prem_usd") or 0.0
    print("\n== по дням (назад): open+ours / atlas, $")
    for d in sorted(dd):
        print(f"  -{d:2}д  ${dd[d][0]:>9,.0f}  ${dd[d][1]:>9,.0f}")


if __name__ == "__main__":
    main(sys.argv[1])
