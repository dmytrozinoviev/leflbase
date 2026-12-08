#!/usr/bin/env python3
"""EB3 (08.11.2026): кривая «ставка билдеру → сколько остаётся нам» по фактам EB2 (eb_collect.py).

На каждую tx ликвидации из EB2:
  G  — валовая прибыль победителя ДО платы за место и газа (USD) = чистый приход токенов и натива на адреса
       победителя (from, to, liquidator + EOA, куда он выводит прибыль в той же tx) + то, что он перевёл билдеру
       внутри tx. Цены — DefiLlama на час события.
  W  — плата за место: перевод билдеру (miner) внутри tx + платёжная tx бандла + чаевые приоритета.
  gb — базовый газ (baseFee × gasUsed) — платит любой.
  триггер — что стоит прямо перед ней в блоке: SVR (DualAggregator / SecondaryRoundIdUpdated), обычный Chainlink,
       своя tx бота, прочее.

Модель «нас»: наш валовый = α·G (α — качество выхода; AaveLiquidatorV5 на форках Gnosis/Monad 0.96–0.98).
Победить = заплатить билдеру больше W победителя (его ставка известна из цепи; ставки проигравших не видны —
это нижняя граница того, что надо было перебить). Политики:
  «доля f» — ставим f·(α·G); берём, если f·α·G > W и остаётся > 0;
  «оракул» — ставим W + 1 % (знаем ставку победителя заранее) — потолок, недостижимый на практике.
Это ВЕРХНЯЯ граница: лидеры перебьют, если мы начнём забирать их события (рефлекс аукциона).

    python eb_curve.py eb2.json.gz > report.txt
"""
import gzip
import json
import statistics as st
import sys
import time
from collections import Counter, defaultdict

BUCKETS = [(0, 100), (100, 1000), (1000, 10000), (10000, 1e18)]
BNAME = ["<$100", "$100–1k", "$1k–10k", "≥$10k"]


def bucket(p):
    for i, (lo, hi) in enumerate(BUCKETS):
        if lo <= p < hi:
            return i
    return 0


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def trigger(r):
    for p in r.get("prev") or []:
        kinds = {o[0] for o in p.get("oracle") or []}
        tv = " ".join(str(o[2]) for o in p.get("oracle") or [])
        if "svr_secondary" in kinds or "DualAggregator" in tv:
            return "svr"
        if kinds:
            return "chainlink"
    if any(p.get("same_from") for p in (r.get("prev") or [])[:1]):
        return "own_prev"
    return "other"


def main():
    d = json.load(gzip.open(sys.argv[1]))
    dec = d["decimals"]
    rows = [r for r in d["rows"] if "err" not in r and r.get("eth_usd")]
    days = (d["window"][1] - d["window"][0]) / 86400
    miners = {r["miner"] for r in rows}
    # билдеры вне miner (BSC: miner = валидатор, билдеру платят отдельно): адреса без кода, которым платят натив
    # (внутри tx или платёжной tx бандла) ≥ 3 разных бота
    payers = defaultdict(set)
    for r in rows:
        for t in r.get("nat_eoa_out") or []:
            payers[t].add(r["to"])
        for p in r.get("pay") or []:
            if len(p) > 3 and p[3] in ("0x", "0x0"):
                payers[p[0]].add(r["to"])
    extra = {t for t, b in payers.items() if len(b) >= 3} - miners
    builders = miners | extra
    chain = d.get("chain", 1)
    per30 = 30 / days

    out, bad = [], Counter()
    for r in rows:
        eth = r["eth_usd"]
        miner = r["miner"]
        A = set(r["A"]) | ((set(r.get("eoa_out") or []) | set(r.get("nat_eoa_out") or [])) - builders)
        net, unpriced = defaultdict(int), False
        for ad, s, t, v in r["tok"]:
            if t in A and s not in A:
                net[ad] += v
            elif s in A and t not in A:
                net[ad] -= v
        tok_usd = 0.0
        for ad, v in net.items():
            if v == 0:
                continue
            px, dc = r["px"].get(ad), dec.get(ad)
            if px is None or dc is None:
                unpriced = True
                continue
            tok_usd += v / 10 ** dc * px
        nat_net = sum(v for s, t, v in r["nat"] if t in A and s not in A) - sum(v for s, t, v in r["nat"] if s in A and t not in A)
        bribe_tx = sum(v for s, t, v in r["nat"] if t == miner or (t in extra and s in A))
        bribe_A = sum(v for s, t, v in r["nat"] if (t == miner or t in extra) and s in A)
        # платёжная tx бандла — только перевод билдеру (адрес miner любого блока окна); прочие переводы того же
        # отправителя в блоке (пополнение своих адресов, свопы) — не плата за место
        pay = sum(p[1] for p in r.get("pay") or [] if p[0] in builders)
        G = tok_usd + (nat_net + bribe_A) / 1e18 * eth
        W = (bribe_tx + pay + r["tip_wei"]) / 1e18 * eth
        gb = (r["fee_wei"] - r["tip_wei"]) / 1e18 * eth
        P = r["premium"]
        x = dict(tx=r["tx"], ts=r["ts"], P=P, G=G, W=W, gb=gb, trig=trigger(r), proto="+".join(r["protocols"]),
                 bot=r["to"], miner=miner, idx=r["idx"], unpriced=unpriced, net=G - W - gb,
                 miner_out=r.get("miner_out") or [])
        if r.get("trace_err"):
            bad["нет трассы"] += 1                  # переводы натива (и билдеру внутри tx) не видны
        elif unpriced:
            bad["есть токен без цены"] += 1
        elif not (0.5 * P - 20 <= G <= 1.5 * P + 50):
            bad["G вне [0.5P, 1.5P]"] += 1          # прибыль ушла на контракт вне A (казна бота), учёт внутри протокола (Dolomite)
        else:
            x["clean"] = True
        out.append(x)
    # G/P у чистых tx — сколько премии победитель реально выносит после выхода из залога
    ratio = defaultdict(list)
    for x in out:
        if x.get("clean") and x["P"] > 20:
            ratio[x["proto"]].append(x["G"] / x["P"])
    allr = [v for vs in ratio.values() for v in vs]
    kglob = st.median(allr) if allr else float("nan")
    kp = {p: st.median(v) for p, v in ratio.items() if len(v) >= 5}
    for x in out:
        x["G_src"] = "цепь" if x.get("clean") else "нет"
    # Кривую считаем ТОЛЬКО по tx с G из цепи. Подстановка G = P×k для остальных проверена на пробе 300 tx и
    # отвергнута: среди них самоликвидации / делевередж через Morpho напрямую (P $68k, G 0, плата 0) и рынки с
    # плохим долгом — подстановка рисует фантомную прибыль. Их доля премии печатается отдельно.
    good = [x for x in out if x.get("clean")]
    T0 = time.strftime("%Y-%m-%d", time.gmtime(d["window"][0]))
    T1 = time.strftime("%Y-%m-%d", time.gmtime(d["window"][1]))

    print(f"EB3 — {'Ethereum' if chain == 1 else 'BSC' if chain == 56 else chain}: кривая «ставка билдеру → остаток нам», окно {T0} … {T1} ({days:.0f} сут), "
          f"tx с премией ≥ ${d['min_prem']}: {len(d['rows'])}, без ошибок сбора {len(rows)}, "
          f"G не чисто у {sum(bad.values())}: {dict(bad)}")
    sp = sum(x["P"] for x in out)
    sm = sum(x["P"] for x in good)
    print(f"премия по протоколу: ${sp:,.0f} (≈ ${sp * per30:,.0f}/30 сут); G измерен из цепи у {len(good)} tx = "
          f"{sm / max(sp, 1):.0%} премии — кривая только по ним; G/P у них (медиана): "
          + ", ".join(f"{p} {k:.2f}" for p, k in sorted(kp.items())) + f" (общая {kglob:.2f})")
    un = [x for x in out if not x.get("clean")]
    unp = Counter()
    for x in un:
        unp[x["proto"]] += x["P"]
    print(f"без G: {len(un)} tx, премия ${sum(x['P'] for x in un) * per30:,.0f}/30 сут, плата за место у них "
          f"${sum(x['W'] for x in un) * per30:,.0f}/30 сут; по протоколам: "
          + ", ".join(f"{p} ${v * per30:,.0f}" for p, v in unp.most_common()) + "\n")

    def summary(name, xs):
        if not xs:
            return
        P = sum(x["P"] for x in xs)
        G = sum(x["G"] for x in xs)
        W = sum(x["W"] for x in xs)
        gb = sum(x["gb"] for x in xs)
        sh = [x["W"] / x["G"] for x in xs if x["G"] > 1]
        bots = Counter()
        for x in xs:
            bots[x["bot"]] += x["G"]
        top = bots.most_common(3)
        print(f"  {name:<22} tx {len(xs):5}  P ${P * per30:>9,.0f}/30с  G ${G * per30:>9,.0f}  W ${W * per30:>9,.0f} "
              f"({W / max(G, 1):5.1%} G)  газ ${gb * per30:>6,.0f}  нетто победителям ${(G - W - gb) * per30:>8,.0f}  | "
              f"W/G на tx p25 {q(sh, .25):.0%} p50 {q(sh, .5):.0%} p75 {q(sh, .75):.0%} p90 {q(sh, .9):.0%} | "
              f"ботов {len(bots)}, топ-1 {top[0][1] / max(G, 1):.0%}, топ-3 {sum(v for _, v in top) / max(G, 1):.0%}")

    print("== 1. Сколько и кому (на 30 сут; G — валовая победителя до платы, W — плата за место, % — W от G)")
    summary("все годные", good)
    for t in ("svr", "chainlink", "own_prev", "other"):
        summary(f"триггер {t}", [x for x in good if x["trig"] == t])
    for p in sorted({x["proto"] for x in good}, key=lambda p: -sum(x["P"] for x in good if x["proto"] == p)):
        summary(f"протокол {p}", [x for x in good if x["proto"] == p])
    for i, n in enumerate(BNAME):
        summary(f"приз {n}", [x for x in good if bucket(x["P"]) == i])
    gp = [x["G"] / x["P"] for x in good if x["P"] > 20]
    print(f"\n  G/премия (выход из залога у победителя): p25 {q(gp, .25):.0%} p50 {q(gp, .5):.0%} p75 {q(gp, .75):.0%}")

    print("\n== 2. Кривая для нас: ставим долю f нашего валового (α·G) билдеру; берём, где перебили W победителя; $/30 сут")
    for alpha in (1.0, 0.95, 0.9):
        print(f"  α = {alpha}:")
        for scope, xs in (("все", good), ("без SVR", [x for x in good if x["trig"] != "svr"]),
                          ("только SVR", [x for x in good if x["trig"] == "svr"])):
            cells = []
            for f in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
                won = [x for x in xs if alpha * x["G"] > 0 and f * alpha * x["G"] > x["W"]
                       and alpha * x["G"] * (1 - f) - x["gb"] > 0]
                keep = sum(alpha * x["G"] * (1 - f) - x["gb"] for x in won)
                cells.append(f"f{int(f * 100)}: ${keep * per30:>7,.0f} ({len(won) * per30:>4.0f} tx)")
            orc = [x for x in xs if alpha * x["G"] - x["W"] * 1.01 - x["gb"] > 0]
            ok = sum(alpha * x["G"] - x["W"] * 1.01 - x["gb"] for x in orc)
            print(f"    {scope:<11} " + " | ".join(cells) + f" || оракул ${ok * per30:,.0f} ({len(orc) * per30:.0f} tx)")

    print("\n== 3. Оракул по корзинам приза (α = 0.95, без SVR): сколько остаётся, если перебить победителя на 1 %")
    ns = [x for x in good if x["trig"] != "svr"]
    for i, n in enumerate(BNAME):
        xs = [x for x in ns if bucket(x["P"]) == i]
        orc = [x for x in xs if 0.95 * x["G"] - x["W"] * 1.01 - x["gb"] > 0]
        print(f"  {n:<8} tx {len(xs) * per30:5.0f}/30с  выигрываемых {len(orc) * per30:5.0f}  остаток ${sum(0.95 * x['G'] - x['W'] * 1.01 - x['gb'] for x in orc) * per30:>8,.0f}")

    print("\n== 4. Победители (боты = to tx) — топ-12 по G")
    bots = defaultdict(lambda: [0, 0.0, 0.0, Counter()])
    for x in good:
        b = bots[x["bot"]]
        b[0] += 1
        b[1] += x["G"]
        b[2] += x["W"]
        b[3][x["trig"]] += 1
    G = sum(x["G"] for x in good)
    for bot, (n, g, w, tc) in sorted(bots.items(), key=lambda kv: -kv[1][1])[:12]:
        print(f"  {bot}  tx {n:4}  G ${g * per30:>9,.0f}/30с ({g / max(G, 1):4.0%})  W/G {w / max(g, 1):4.0%}  {dict(tc)}")

    print(f"\n== 4b. Билдеры: miner блоков {len(miners)}, ещё вычислены по платежам ≥ 3 ботов: {len(extra)}")
    bc = Counter()
    for x in good:
        bc[x["miner"]] += x["W"]
    print("  W по miner блока (топ-6): " + ", ".join(f"{m[:10]} ${v * per30:,.0f}" for m, v in bc.most_common(6)))
    for t in sorted(extra, key=lambda t: -len(payers[t]))[:8]:
        print(f"  билдер-получатель {t}  платят ботов {len(payers[t])}")

    print("\n== 5. SVR: кому miner переводит в блоках SVR-ликвидаций (возвраты аукциона) — топ-8 получателей")
    rc = Counter()
    for x in good:
        if x["trig"] == "svr":
            for to, v, _ in x["miner_out"]:
                rc[to] += v / 1e18
    for to, v in rc.most_common(8):
        print(f"  {to}  {v:.3f} ETH за окно")

    print("\n== 6. Помесячно (годные): премия, G, W, оракул-остаток α 0.95 без SVR")
    mo = defaultdict(list)
    for x in good:
        mo[time.strftime("%Y-%m", time.gmtime(x["ts"]))].append(x)
    for m, xs in sorted(mo.items()):
        o = sum(0.95 * x["G"] - x["W"] * 1.01 - x["gb"] for x in xs
                if x["trig"] != "svr" and 0.95 * x["G"] - x["W"] * 1.01 - x["gb"] > 0)
        print(f"  {m}  tx {len(xs):5}  P ${sum(x['P'] for x in xs):>10,.0f}  G ${sum(x['G'] for x in xs):>10,.0f}  "
              f"W ${sum(x['W'] for x in xs):>10,.0f}  оракул ${o:>8,.0f}")

    print("\n== 7. Топ-15 tx по G")
    for x in sorted(good, key=lambda x: -x["G"])[:15]:
        print(f"  {x['tx'][:14]} {x['proto']:<10} {x['trig']:<9} P ${x['P']:>9,.0f}  G ${x['G']:>9,.0f}  W ${x['W']:>9,.0f} "
              f"({x['W'] / max(x['G'], 1):4.0%})  idx {x['idx']}  bot {x['bot'][:10]}")
    json.dump(out, gzip.open(sys.argv[1].replace(".json.gz", "_rows.json.gz"), "wt"))


if __name__ == "__main__":
    main()
