"""BR9a — разбор реплея рынка Morpho (br9_market_replay.py): сколько взял бы текущий код и где теряет.

    python3 scripts/br9_report.py probe.jsonl

Классы события (в периметре, премия ≥ min):
  would_take       — наш блок L раньше блока победителя N, tx исполняется с прибылью;
  race_soft        — L == N, tx исполняется; победитель не на верху блока (idx > 3 или чаевые < 1 gwei) —
                     наш выстрел по времени (верх N*) или реактивный с любыми чаевыми впереди;
  race_top         — L == N, победитель на верху блока с чаевыми ≥ 1 gwei: решает ставка (капитал KEY_1);
  lost_late        — L > N: окно короче нашей реакции;
  same_block       — ликвидируема только внутри блока победителя (бэкран разлока/transmit в том же блоке);
  unreachable_atlas — то же, но победитель — Atlas (разлок в своей tx);
  engine_reject / sim_revert / sim_skip — движок отказал / tx ревертнула бы / предпроверка v5 отказала.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict

TOP_IDX, TOP_TIP = 3, 1.0


def cls_of(e: dict) -> str:
    c = e.get("cls")
    if c == "race_same_block":
        return "race_top" if (e.get("idx", 99) <= TOP_IDX and (e.get("tip_gwei") or 0) >= TOP_TIP) else "race_soft"
    return c or "?"


def money(x: float) -> str:
    return f"${x:,.0f}"


def main() -> None:
    evs, meta = [], {}
    for line in open(sys.argv[1]):
        r = json.loads(line)
        if r.get("k") == "ev":
            evs.append(r)
        elif r.get("k") == "meta":
            meta = r
    print(f"BR9a реплей рынка Morpho Base через текущий код — {meta.get('ts', '?')}")
    print(f"событий Liquidate {len(evs)}, rpc {meta.get('rpc')} (сбоев {meta.get('rpc_failed')}), узлы "
          f"{meta.get('nodes')}, {meta.get('sec')} с; MORPHO_MIN_PROFIT_USD {meta.get('min_profit_usd')}, "
          f"MIN_DEBT {meta.get('min_debt_usd')}, вотчлист HF < {meta.get('watch_hf')}, "
          f"cbZEC {'в периметре' if meta.get('perimeter_cbzec') else 'вне'}")
    if evs:
        t0 = min(e.get("ts") or 1e12 for e in evs)
        t1 = max(e.get("ts") or 0 for e in evs)
        print(f"окно событий: {time.strftime('%d.%m %H:%M', time.gmtime(t0))} → "
              f"{time.strftime('%d.%m %H:%M', time.gmtime(t1))} UTC")

    # 1. сегменты
    seg = defaultdict(lambda: [0, 0.0])
    for e in evs:
        k = ("периметр" if e.get("in_perimeter") else "вне периметра", e.get("seg"))
        seg[k][0] += 1
        seg[k][1] += e.get("prem_usd") or 0.0
    print("\n## 1. Сегменты (премия по Chainlink на блоке события, LIF)")
    for k in sorted(seg):
        print(f"  {k[0]:14s} {k[1]:8s} событий {seg[k][0]:5d}  премия {money(seg[k][1])}")

    per = [e for e in evs if e.get("in_perimeter") and e.get("cls") not in ("dust", "outside")]
    nfail = sum(1 for e in per if e.get("cls") in ("rpc_fail", "error"))
    print(f"\nв периметре с премией ≥ min: {len(per)}; rpc_fail/error {nfail} "
          f"({100 * nfail / max(1, len(per)):.1f}%) — {'✅ ≤ 2%' if nfail <= 0.02 * max(1, len(per)) else '🔴 > 2%: повтор'}")

    # 2. главная таблица по классам
    order = ["would_take", "race_soft", "race_top", "lost_late", "same_block", "unreachable_atlas",
             "engine_reject", "sim_revert", "sim_skip", "rpc_fail", "error"]
    agg = defaultdict(lambda: {"n": 0, "prem": 0.0, "sim": 0.0, "win": 0.0, "wgas": 0.0})
    for e in per:
        a = agg[(cls_of(e), e.get("seg"))]
        a["n"] += 1
        a["prem"] += e.get("prem_usd") or 0.0
        a["sim"] += e.get("sim_usd") or 0.0
        a["win"] += e.get("win_usd") or 0.0
        a["wgas"] += e.get("win_gas_usd") or 0.0
    print("\n## 2. Классы (в периметре) — премия победителей / наша прибыль по eth_call / прибыль победителя до газа")
    print(f"  {'класс':18s} {'сегм':6s} {'соб':>4s} {'премия':>10s} {'наша sim':>10s} {'победит.':>10s} {'газ поб.':>9s}")
    for c in order + sorted({k[0] for k in agg} - set(order)):
        for s in ("open", "atlas", "ours", "unknown"):
            a = agg.get((c, s))
            if a:
                print(f"  {c:18s} {s:6s} {a['n']:4d} {money(a['prem']):>10s} {money(a['sim']):>10s} "
                      f"{money(a['win']):>10s} {money(a['wgas']):>9s}")
    opn = [e for e in per if e.get("seg") == "open"]
    tot = sum(e.get("prem_usd") or 0 for e in opn)
    take = [e for e in opn if cls_of(e) == "would_take"]
    soft = [e for e in opn if cls_of(e) == "race_soft"]
    top = [e for e in opn if cls_of(e) == "race_top"]
    s_take, s_soft, s_top = (sum(e.get("sim_usd") or 0 for e in x) for x in (take, soft, top))
    print(f"\n  ОТКРЫТЫЙ сегмент: премия {money(tot)}; tx прошла бы и мы раньше/без гонки за верх: "
          f"{len(take) + len(soft)} событий, наша прибыль sim {money(s_take + s_soft)} "
          f"(would_take {money(s_take)} + race_soft {money(s_soft)}); гонка за верх блока: {len(top)} / {money(s_top)}")

    # 3. путь и триггер
    print("\n## 3. Путь (открытый сегмент, tx исполняется: would_take + race_*)")
    pt = defaultdict(lambda: [0, 0.0])
    for e in take + soft + top:
        k = (e.get("path"), e.get("trigger"), cls_of(e))
        pt[k][0] += 1
        pt[k][1] += e.get("sim_usd") or 0
    for k in sorted(pt, key=lambda x: -pt[x][1]):
        print(f"  path={k[0]!s:9s} trigger={k[1]!s:9s} {k[2]:11s} {pt[k][0]:4d}  sim {money(pt[k][1])}")
    win = defaultdict(int)
    for e in opn:
        if e.get("window") is not None and e.get("cls") not in ("same_block",):
            w = e["window"]
            win["0" if w == 0 else "1" if w == 1 else "2–5" if w <= 5 else "6–30" if w <= 30 else ">30"] += 1
    print(f"  окно N−K (блоков по 2 с), открытые: {dict(win)}")

    # 4. недели
    print("\n## 4. По неделям (открытый сегмент)")
    wk = defaultdict(lambda: [0, 0.0, 0.0, 0.0, 0.0])
    for e in opn:
        w = time.strftime("%G-W%V", time.gmtime(e.get("ts") or 0))
        r = wk[w]
        r[0] += 1
        r[1] += e.get("prem_usd") or 0
        c = cls_of(e)
        r[2] += (e.get("sim_usd") or 0) if c in ("would_take", "race_soft") else 0
        r[3] += (e.get("sim_usd") or 0) if c == "race_top" else 0
        r[4] += (e.get("prem_usd") or 0) if c in ("engine_reject", "sim_revert", "sim_skip", "lost_late") else 0
    print(f"  {'неделя':9s} {'соб':>4s} {'премия':>9s} {'берём sim':>10s} {'верх sim':>9s} {'потери':>8s}")
    for w in sorted(wk):
        r = wk[w]
        print(f"  {w:9s} {r[0]:4d} {money(r[1]):>9s} {money(r[2]):>10s} {money(r[3]):>9s} {money(r[4]):>8s}")

    # 5. гонка за верх: ставка
    print("\n## 5. Гонка за верх блока (race_top): ставка, которой победил соперник, на НАШ газ")
    for e in sorted(top, key=lambda x: -(x.get("sim_usd") or 0))[:15]:
        eth = (e.get("win_gas_usd") or 0) / max(1e-9, (e.get("win_gas") or 1))     # $/газ победителя
        bid = eth * (e.get("sim_gas") or 0)
        print(f"  {time.strftime('%d.%m %H:%M', time.gmtime(e['ts']))} {e['pair']:12s} idx {e['idx']:>3} "
              f"tip {e.get('tip_gwei', 0):7.2f} gwei  газ поб. {money(e.get('win_gas_usd') or 0):>6s}  "
              f"наш газ по его цене ≈ {money(bid):>6s}  наша sim {money(e.get('sim_usd') or 0):>7s}  "
              f"поб. {money(e.get('win_usd') or 0):>7s}")

    # 6. потери: причины
    print("\n## 6. Потери исполнителя/движка (открытый сегмент) — причины")
    why = defaultdict(lambda: [0, 0.0])
    for e in opn:
        if cls_of(e) in ("engine_reject", "sim_revert", "sim_skip", "lost_late", "rpc_fail", "error"):
            k = (cls_of(e), (e.get("why") or "")[:70])
            why[k][0] += 1
            why[k][1] += e.get("prem_usd") or 0
    for k in sorted(why, key=lambda x: -why[x][1]):
        print(f"  {k[0]:13s} {why[k][0]:4d} {money(why[k][1]):>8s}  {k[1]}")

    # 7. вотчлист
    hv = [e for e in take + soft + top if e.get("hf_t10") is not None]
    inw = [e for e in hv if e["hf_t10"] < (meta.get("watch_hf") or 1.2)]
    print(f"\n## 7. Вотчлист (приближение): HF за 10 мин до K < {meta.get('watch_hf')}: {len(inw)}/{len(hv)} "
          f"исполнимых; вне: " + ", ".join(f"{e['pair']} {time.strftime('%d.%m %H:%M', time.gmtime(e['ts']))} "
                                        f"HF {e['hf_t10']:.2f} sim {money(e.get('sim_usd') or 0)}"
                                        for e in hv if e not in inw)[:600])

    # 8. сверка оценки движка с исполнением
    pairs = [(e["est_usd"], e["sim_usd"]) for e in take + soft + top if e.get("est_usd") and e.get("sim_usd")]
    if pairs:
        rat = sorted(s / est for est, s in pairs if est > 1)
        if rat:
            q = lambda p: rat[min(len(rat) - 1, int(p * len(rat)))]   # noqa: E731
            print(f"\n## 8. sim / оценка движка (est): p10 {q(0.1):.2f} p50 {q(0.5):.2f} p90 {q(0.9):.2f} (n={len(rat)})")

    # 9. топ событий
    print("\n## 9. Топ-20 открытых событий по премии")
    for e in sorted(opn, key=lambda x: -(x.get("prem_usd") or 0))[:20]:
        print(f"  {time.strftime('%d.%m %H:%M', time.gmtime(e['ts']))} {e['pair']:12s} {e['borrower'][:10]} "
              f"prem {money(e.get('prem_usd') or 0):>7s} K→N {e.get('window')!s:>4} {e.get('trigger')!s:8s} "
              f"{e.get('path')!s:8s} idx {e.get('idx'):>3} tip {e.get('tip_gwei', 0):6.2f}  "
              f"{cls_of(e):17s} sim {money(e.get('sim_usd') or 0):>7s} поб. {money(e.get('win_usd') or 0):>7s} "
              f"{(e.get('why') or '')[:40]}")

    # 10. BR9c: тиковая модель — сравнение моделей и событие к событию с базовым прогоном
    tm = [e for e in evs if e.get("tick_mode") and e.get("tick_mode") != "off"]
    if tm:
        print(f"\n## 10. BR9c модель пула (MORPHO_V5_TICK_MODEL={tm[0]['tick_mode']}): выход ног плана / repaid")
        both = [(e.get("out_cp_vs_repaid") or 0, e.get("out_tick_vs_repaid") or 0) for e in tm]
        short = [e for e in tm if (e.get("out_tick_vs_repaid") or 0) < 1.0]
        print(f"  планов {len(both)}; по тиковой модели не окупают repaid: {len(short)}; "
              f"CP > тиков на > 0.5%: {sum(1 for c, t in both if c > t * 1.005)}")
    base_path = os.environ.get("BR9_BASELINE")
    if base_path and os.path.exists(base_path):
        base = {}
        for line in open(base_path):
            b = json.loads(line)
            if b.get("k") == "ev":
                base[(b["tx"], b["borrower"])] = b
        moved: dict = defaultdict(lambda: [0, 0.0, 0.0])
        worse = []
        for e in evs:
            b = base.get((e["tx"], e["borrower"]))
            if b is None:
                continue
            k = (cls_of(b), cls_of(e))
            moved[k][0] += 1
            moved[k][1] += b.get("sim_usd") or 0.0
            moved[k][2] += e.get("sim_usd") or 0.0
            if (e.get("sim_usd") or 0.0) < (b.get("sim_usd") or 0.0) - 0.5:
                worse.append((b, e))
        print(f"\n## 11. Событие к событию с базой {base_path}")
        print(f"  {'было → стало':38s} {'соб':>4s} {'sim было':>10s} {'sim стало':>10s}")
        for (c0, c1), (n, s0, s1) in sorted(moved.items(), key=lambda kv: -kv[1][0]):
            if c0 in ("outside", "atlas") and c0 == c1:
                continue
            print(f"  {c0 + ' → ' + c1:38s} {n:4d} {money(s0):>10s} {money(s1):>10s}")
        tot0 = sum(v[1] for v in moved.values())
        tot1 = sum(v[2] for v in moved.values())
        print(f"  ИТОГО sim: было {money(tot0)}, стало {money(tot1)}; хуже на > $0.5: {len(worse)}")
        for b, e in sorted(worse, key=lambda x: (x[1].get("sim_usd") or 0) - (x[0].get("sim_usd") or 0))[:15]:
            print(f"    {e['pair']:12s} {e['borrower'][:10]} {cls_of(b)}→{cls_of(e)} sim {money(b.get('sim_usd') or 0)}"
                  f"→{money(e.get('sim_usd') or 0)} {(e.get('why') or '')[:50]}")


if __name__ == "__main__":
    main()
