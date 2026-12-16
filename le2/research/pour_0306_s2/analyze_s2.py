"""Сессия 2 (план сессий §4): разбор собранного на pylnist (fetch_s2.py). Без сети.

Запуск: python3 analyze_s2.py <папка сбора> <папка data/ разбора пролива> [раздел …]
Разделы (растут по мере сбора):
  consume — п.3: доля изъятого залога, которую metacall Atlas продаёт в пулы в той же tx → параметр `consume`
            роутера (в разборе 03–06.12 взят наугад: 0.4). Продажа = переводы залога в адреса, выдавшие Swap в этой tx.
  unlock  — п.2: transmit (AnswerUpdated агрегатора Dual) → разлок (SecondaryRoundIdUpdated того же раунда) в блоках;
            доля раундов и денег b0, где постановка по transmit успевает (разлок не раньше transmit + REACT).
  pools   — п.1/п.4: пулы, в которые metacall продал залог: сдвиг цены (тики/резервы) и L в конце b0, b0+1..b0+3
            против b0−1 — восстанавливаются ли к +2..+3 (почему хвост там).
  cutoff  — п.6 (ред. 16.12): победители Morpho вне Atlas по раунду Dual-агрегатора оракула их рынка, действующему в их
            блоке: вступил разлоком (хвост за Atlas) или cutoff 30 с (по времени блока); блок от вступления против
            базы «случайный блок жизни раунда», ставка, место, кто берёт.
"""
import json
import sys
from collections import defaultdict

ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"     # Morpho Liquidate
T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SWAPS = {"0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",       # V3 / Slipstream
         "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",       # Pancake V3
         "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",       # Uniswap V2
         "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b"}       # Aerodrome classic (Solidly)
SWAP_V4 = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"


def receipts(d: str) -> dict:
    out = {}
    for line in open(f"{d}/receipts.jsonl"):
        try:
            h, v = json.loads(line)
        except ValueError:
            continue
        out[h] = v
    return out


def words(data: str) -> list[int]:
    return [int(data[2 + 64 * i: 66 + 64 * i], 16) for i in range((len(data) - 2) // 64)]


def wq(xs: list[tuple[float, float]], q: float) -> float:
    xs = sorted(xs)
    t = sum(w for _, w in xs)
    a = 0.0
    for v, w in xs:
        a += w
        if a >= q * t:
            return v
    return float("nan")


def consume(R: dict, src: str) -> None:
    MK = json.load(open(f"{src}/meta.json"))["MK"]
    S = json.load(open(f"{src}/tx_sum.json"))
    rows = defaultdict(list)                       # tx → строки ликвидаций разбора (USD залога по оракулу)
    for r in json.load(open(f"{src}/rows_k.json")):
        rows[r["tx"]].append(r)
    by_coll = defaultdict(lambda: {"seized_usd": 0.0, "sold_usd": 0.0, "n": 0, "fr": [], "v4": 0, "none": 0})
    for h, v in R.items():
        if v["to"] != ATLAS or v["status"] != 1:
            continue
        seized = defaultdict(int)                  # токен залога → изъято (Morpho Liquidate этой tx)
        for a, tp, data in v["logs"]:
            if a == MORPHO and tp and tp[0] == T_LIQ:
                mk = MK.get(tp[1])
                if mk:
                    seized[mk["coll"].lower()] += words(data)[2]
        if not seized:
            continue
        swappers = {a for a, tp, _ in v["logs"] if tp and (tp[0] in SWAPS or tp[0] == SWAP_V4)}   # v4 — PoolManager
        v4 = any(tp and tp[0] == SWAP_V4 for _, tp, _ in v["logs"])
        sold = defaultdict(int)
        for a, tp, data in v["logs"]:
            if a in seized and tp and tp[0] == T_TRANSFER and len(tp) == 3 and "0x" + tp[2][-40:] in swappers:
                sold[a] += int(data, 16)
        usd = defaultdict(float)                   # залог → USD изъятого по оракулу (строки разбора)
        for r in rows.get(h, []):
            if r["proto"] == "Morpho Blue":
                usd[r["coll"]] += r["seized_usd"] or 0.0
        colls = {r["coll"] for r in rows.get(h, []) if r["proto"] == "Morpho Blue"}
        for tok, amt in seized.items():
            name = next(iter(colls)) if len(seized) == 1 and len(colls) == 1 else tok[:10]
            fr = min(1.0, sold[tok] / amt) if amt else 0.0
            u = sum(usd.values()) if len(seized) == 1 else 0.0
            c = by_coll[tok]
            c["n"] += 1
            c["seized_usd"] += u
            c["sold_usd"] += u * fr
            c["fr"].append((fr, max(u, 1e-9)))
            c["v4"] += v4
            c["none"] += sold[tok] == 0
            c.setdefault("sym", name)
    tot_s = sum(c["seized_usd"] for c in by_coll.values())
    tot_x = sum(c["sold_usd"] for c in by_coll.values())
    print(f"consume — metacall с Morpho: залога по оракулу ${tot_s:,.0f}, продано в той же tx ${tot_x:,.0f} "
          f"({tot_x / tot_s:.0%} по деньгам)" if tot_s else "consume — нет данных")
    print("  залог              metacall  изъято $     продано   доля p25/p50/p75 по деньгам  без продажи  с v4")
    for tok, c in sorted(by_coll.items(), key=lambda kv: -kv[1]["seized_usd"])[:15]:
        q = [wq(c["fr"], x) for x in (.25, .5, .75)]
        print(f"  {c['sym']:<18} {c['n']:>8} {c['seized_usd']:>12,.0f} {c['sold_usd'] / max(c['seized_usd'], 1e-9):>9.0%}"
              f"   {q[0]:.2f} / {q[1]:.2f} / {q[2]:.2f}            {c['none']:>5}  {c['v4']:>5}")


T_ANSWER = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
T_SECONDARY = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
REACT = 3          # tx в пуле через N блоков после transmit (голова N+2 + подпись) — как стенд реплея
DUST = 150         # cutoff Dual 30 с = 150 блоков по 0.2 с


def oracle_logs(d: str) -> list:
    out = []
    for line in open(f"{d}/oracle.jsonl"):
        try:
            out += json.loads(line)[2]
        except (ValueError, TypeError, IndexError):
            continue
    out.sort(key=lambda x: (x[3], x[4]))
    return out


def rounds(logs: list) -> tuple[dict, dict]:
    """(агрегатор, раунд) → transmit (блок, idx, tx) и → разлок (блок, idx, tx). Раунд разлока — uint32 топика/data."""
    tr, un = {}, {}
    for a, t, data, b, i, tx in logs:
        if t[0] == T_ANSWER and len(t) >= 3:
            tr.setdefault((a, int(t[2], 16) & 0xFFFFFFFF), (b, i, tx))
        elif t[0] == T_SECONDARY:
            raw = t[1] if len(t) > 1 else (data if len(data) >= 66 else "0x0")
            un.setdefault((a, int(raw, 16) & 0xFFFFFFFF), (b, i, tx))
    return tr, un


def morpho_rows(src: str) -> dict:
    rows = defaultdict(list)
    for r in json.load(open(f"{src}/rows_k.json")):
        if r["proto"] == "Morpho Blue":
            rows[r["tx"]].append(r)
    return rows


def agg_coll(R: dict, un: dict, rows: dict) -> dict:
    """Агрегатор Dual → залог: разлок в metacall с ликвидациями Morpho этого залога (по большинству)."""
    votes = defaultdict(lambda: defaultdict(float))
    for (a, _r), (_b, _i, tx) in un.items():
        for r in rows.get(tx, []):
            votes[a][r["coll"]] += r["seized_usd"] or 0.0
    return {a: max(v, key=v.get) for a, v in votes.items() if v}


def hist(xs: list[tuple[int, float]], bins: list[tuple[str, int, int]]) -> str:
    tot_n, tot_w = len(xs) or 1, sum(w for _, w in xs) or 1e-9
    out = []
    for name, lo, hi in bins:
        sel = [(x, w) for x, w in xs if lo <= x <= hi]
        out.append(f"{name}: {len(sel)} ({len(sel) / tot_n:.0%} раундов, {sum(w for _, w in sel) / tot_w:.0%} денег)")
    return "; ".join(out)


def unlock(R: dict, d: str, src: str) -> None:
    logs = oracle_logs(d)
    tr, un = rounds(logs)
    rows = morpho_rows(src)
    ac = agg_coll(R, un, rows)
    deltas, money, atlas_un, no_tr = [], [], 0, 0
    for key, (bu, iu, txu) in un.items():
        t = tr.get(key)
        if t is None:
            no_tr += 1
            continue
        dl = bu - t[0]
        usd = sum(r["seized_usd"] or 0.0 for r in rows.get(txu, []))
        deltas.append((dl, 1.0))
        if usd > 0:
            money.append((dl, usd))
        atlas_un += R.get(txu, {}).get("to") == ATLAS
    print(f"unlock — раундов Dual с разлоком {len(un)} (агрегаторов {len({a for a, _ in un})}), без transmit в логах {no_tr}; "
          f"разлок в metacall с ликвидациями (есть в квитанциях) {atlas_un}")
    bins = [("тот же блок", 0, 0), ("+1", 1, 1), ("+2", 2, 2), ("+3..5", 3, 5), ("+6..20", 6, 20), ("+21..150", 21, 150),
            ("> 150", 151, 10 ** 9)]
    print("  все раунды:            " + hist(deltas, bins))
    print("  раунды с деньгами b0:  " + hist(money, bins))
    ok = sum(w for x, w in money if x >= REACT)
    ok2 = sum(w for x, w in money if x >= REACT - 1)
    tot = sum(w for _, w in money) or 1e-9
    print(f"  постановка по transmit успевает (разлок ≥ transmit+{REACT}): {ok / tot:.0%} денег b0 "
          f"(при реакции N+{REACT - 1}: {ok2 / tot:.0%}); медиана по деньгам {wq(money, .5)} блоков, p25 {wq(money, .25)}, "
          f"p75 {wq(money, .75)}")
    by = defaultdict(list)
    for (a, r), (bu, _i, txu) in un.items():
        t = tr.get((a, r))
        usd = sum(x["seized_usd"] or 0.0 for x in rows.get(txu, []))
        if t and usd > 0:
            by[ac.get(a, a[:10])].append((bu - t[0], usd))
    print("  по залогу (деньги b0): раундов, медиана блоков по деньгам, доля денег с запасом ≥ REACT")
    for c, xs in sorted(by.items(), key=lambda kv: -sum(w for _, w in kv[1]))[:10]:
        tw = sum(w for _, w in xs)
        print(f"    {c:<10} {len(xs):>4}  ${tw:>11,.0f}  p50 {wq(xs, .5):>4}  ≥{REACT}: {sum(w for x, w in xs if x >= REACT) / tw:.0%}")


def _tick(h: str | None) -> int | None:
    if not h or len(h) < 130:
        return None
    v = int(h[66:130], 16)
    return v - (1 << 256) if v >= 1 << 255 else v


def _px(st: list) -> tuple[str, float] | None:
    """Цена пула в «тиках» (1 тик = 1 б.п.): V3 — tick из slot0, V2/classic — log1.0001(r1/r0)."""
    import math
    tk = _tick(st[0])
    if tk is not None:
        return "v3", float(tk)
    r = st[2]
    if r and len(r) >= 130:
        r0, r1 = int(r[2:66], 16), int(r[66:130], 16)
        if r0 and r1:
            return "v2", math.log(r1 / r0) / math.log(1.0001)
    return None


def pools(R: dict, d: str, src: str) -> None:
    rows = morpho_rows(src)
    need = {}                                   # metacall → (b0, пулы продажи, деньги)
    for h, v in R.items():
        if v["to"] != ATLAS or v["status"] != 1 or not rows.get(h):
            continue
        sw = {a for a, tp, _ in v["logs"] if tp and tp[0] in SWAPS}
        if sw:
            need[h] = (v["blk"], sw, sum(r["seized_usd"] or 0.0 for r in rows[h]))
    blocks = {b + k for b, _, _ in need.values() for k in (-1, 0, 1, 2, 3)}
    st = {}
    for line in open(f"{d}/states.jsonl"):
        b = int(line[1:line.index(",")])
        if b in blocks:
            st[b] = json.loads(line)[1]
    moves = {k: [] for k in (0, 1, 2, 3)}       # |сдвиг| в тиках против b0−1, вес — деньги metacall
    rec = {k: [] for k in (1, 2, 3)}            # доля сдвига b0, оставшаяся к b0+k
    lq = {k: [] for k in (0, 1, 2, 3)}
    seen = 0
    for h, (b0, sw, usd) in need.items():
        base = st.get(b0 - 1, {})
        for p in sw:
            if p not in base:
                continue
            p0 = _px(base[p])
            if p0 is None:
                continue
            seen += 1
            w = usd / len(sw)
            m0 = None
            for k in (0, 1, 2, 3):
                s = st.get(b0 + k, {}).get(p)
                pk = _px(s) if s else None
                if pk is None:
                    continue
                mv = abs(pk[1] - p0[1])
                moves[k].append((mv, w))
                if k == 0:
                    m0 = mv
                elif m0 and m0 >= 5:
                    rec[k].append((mv / m0, w))
                if p0[0] == "v3" and base[p][1] and s[1]:
                    l0, l1 = int(base[p][1][:66], 16), int(s[1][:66], 16)
                    if l0:
                        lq[k].append((l1 / l0, w))
    print(f"pools — metacall с Morpho и свопом: {len(need)}; пар (metacall, пул) со снимком b0−1: {seen}")
    print("  |сдвиг цены| пулов продажи против b0−1, тики (1 тик ≈ 1 б.п.), по деньгам p50 / p75 / p90:")
    for k in (0, 1, 2, 3):
        q = [wq(moves[k], x) for x in (.5, .75, .9)]
        print(f"    конец b0+{k}: {q[0]:7.1f} / {q[1]:7.1f} / {q[2]:7.1f}   (n {len(moves[k])})")
    print("  доля сдвига b0, оставшаяся к b0+k (пулы со сдвигом ≥ 5 тиков), по деньгам p25 / p50 / p75:")
    for k in (1, 2, 3):
        q = [wq(rec[k], x) for x in (.25, .5, .75)]
        print(f"    b0+{k}: {q[0]:.2f} / {q[1]:.2f} / {q[2]:.2f}   (n {len(rec[k])})")
    print("  L (V3) к b0−1, по деньгам p25 / p50 / p75:")
    for k in (0, 1, 2, 3):
        q = [wq(lq[k], x) for x in (.25, .5, .75)]
        print(f"    b0+{k}: {q[0]:.3f} / {q[1]:.3f} / {q[2]:.3f}")


CUT_SEC = 30       # cutoff Dual: раунд отдаётся без разлока, когда recordedTimestamp + 30 < block.timestamp (v1 SS3)
NEAR = 20          # «близко к вступлению раунда», блоков


def block_ts(src: str):
    """Время блока по парам (блок, ts) из строк разбора: на Base блок 0.2 с, время — целые секунды, 5 блоков на секунду.
    ts(b) = ⌊(b + K) / 5⌋, K — по первому блоку секунды; проверка, что все пары ложатся в одну решётку."""
    vs = [5 * r["ts"] - r["blk"] for r in json.load(open(f"{src}/rows_k.json")) if r.get("ts") and r.get("blk")]
    k = max(vs)
    if min(vs) < k - 4:
        raise SystemExit(f"время блока не ложится в 5 блоков/с: 5·ts − b от {min(vs)} до {k}")
    return lambda b: (b + k) // 5


def eff_rounds(tr: dict, un: dict, ts_of) -> dict:
    """Агрегатор → [(раунд, блок transmit, блок вступления, как)] по номеру раунда. Вступление — разлок (Secondary) или
    первый блок с ts > ts(transmit) + CUT_SEC (cutoff), что раньше."""
    out = defaultdict(list)
    for (a, rd), (t, _i, _tx) in tr.items():
        lim = ts_of(t) + CUT_SEC
        c = t + 5 * CUT_SEC - 10                    # ниже границы (5 блоков/с), затем шагом до первого ts > lim
        while ts_of(c) <= lim:
            c += 1
        u = un.get((a, rd))
        e, how = (u[0], "разлок") if u and u[0] <= c else (c, "cutoff")
        out[a].append((rd, t, e, how))
    for a in out:
        out[a].sort()
    return out


def eff_round(rs: list, bw: int) -> tuple | None:
    """Раунд, действующий в блоке bw: старший по номеру из вступивших (вступление ≤ bw).
    → (раунд, как, блок вступления, блок transmit, вступление следующего раунда | None)."""
    for i in range(len(rs) - 1, -1, -1):
        rd, t, e, how = rs[i]
        if t <= bw and e <= bw:
            nxt = min((x[2] for x in rs[i + 1:i + 8] if x[2] > e), default=None)
            return rd, how, e, t, nxt
    return None


def oracle_aggs(R: dict, un: dict, MK: dict) -> dict:
    """Оракул рынка Morpho → Dual-агрегаторы: разлок агрегатора в metacall, ликвидирующем рынки этого оракула (доля
    голосов оракула ≥ 20%; оракул из двух Dual-фидов получит оба)."""
    votes = defaultdict(lambda: defaultdict(int))
    for (a, _r), (_b, _i, tx) in un.items():
        v = R.get(tx)
        if not v:
            continue
        for o in {MK[tp[1]]["oracle"] for ad, tp, _d in v["logs"] if ad == MORPHO and tp and tp[0] == T_LIQ and tp[1] in MK}:
            votes[o][a] += 1
    return {o: {a for a, n in vs.items() if n >= 0.2 * sum(vs.values())} for o, vs in votes.items()}


def cutoff(R: dict, d: str, src: str) -> None:
    """п.6 (ред. 16.12 после ревью): победитель Morpho вне Atlas → оракул его рынка (Liquidate) → Dual-агрегаторы оракула
    → раунд, действующий в блоке победителя, и как он вступил: разлоком Atlas (хвост за разлоком, класс M1) или cutoff
    30 с (никто не разлочил, класс сессии 7). dt — блоки от вступления; база — доля, которая легла бы в ≤ NEAR блоков
    при приходе в случайный блок жизни раунда (до вступления следующего): без неё «близко» ничего не значит."""
    MK = json.load(open(f"{src}/meta.json"))["MK"]
    ts_of = block_ts(src)
    tr, un = rounds(oracle_logs(d))
    rows = morpho_rows(src)
    oa = oracle_aggs(R, un, MK)
    mapped = {a for s_ in oa.values() for a in s_}
    rs = eff_rounds({k: v for k, v in tr.items() if k[0] in mapped}, un, ts_of)
    n_cut = sum(1 for a in rs for i, x in enumerate(rs[a]) if x[3] == "cutoff"
                and all(y[2] > x[2] for y in rs[a][i + 1:i + 8]))       # вступил по cutoff и действовал хоть блок
    out = []
    for h, xs in rows.items():
        v = R.get(h)
        if not v or v["to"] == ATLAS or v.get("status") != 1:
            continue
        mkts = {tp[1] for ad, tp, _d in v["logs"] if ad == MORPHO and tp and tp[0] == T_LIQ and tp[1] in MK}
        aggs = {a for mk in mkts for a in oa.get(MK[mk]["oracle"], ())}
        bw, best = v["blk"], None
        for a in aggs:
            e = eff_round(rs.get(a, []), bw)
            if e and (best is None or e[2] > best[1][2]):
                best = (a, e)
        prem = sum(x["prem"] or 0.0 for x in xs)
        row = {"multi": len(aggs) > 1, "c": "+".join(sorted({x["coll"] for x in xs})), "prem": prem, "tip": (xs[0].get("tip") or 0) / 1e9,
               "idx": v["idx"], "from": v["from"], "dual": bool(aggs), "how": None, "dt": None, "key": None, "life": None}
        if best:
            a, (rd, how, e, t, nxt) = best
            row |= {"how": how, "dt": bw - e, "key": (a, rd), "life": (nxt - e) if nxt else None}
        out.append(row)
    tot = sum(x["prem"] for x in out) or 1e-9
    m = lambda xs: sum(x["prem"] for x in xs)
    by_how = defaultdict(list)
    for x in out:
        by_how[x["how"] if x["how"] else ("Dual, раунда нет в логах" if x["dual"] else "оракул без Dual-разлоков")].append(x)
    print(f"cutoff — победителей Morpho вне Atlas: {len(out)}, премия ${tot:,.0f}; оракулов с Dual {len(oa)}, агрегаторов "
          f"{len(mapped)}; их раундов, вступивших по cutoff (и действовавших): {n_cut}")
    multi = [x for x in out if x["multi"]]                # ревью: привязка по голосам — у оракула могли оказаться чужие
    print(f"  оракулов с ≥ 2 агрегаторами: {sum(1 for v in oa.values() if len(v) > 1)}; у их победителей ${m(multi):,.0f} "
          f"({m(multi) / tot:.0%} денег) — для них dt может быть занижен (берётся самое свежее вступление)")
    print("  как вступил раунд, действующий в блоке победителя (по деньгам):")
    for k, xs in sorted(by_how.items(), key=lambda kv: -m(kv[1])):
        print(f"    {k:<28} {len(xs):>5}  ${m(xs):>11,.0f}  ({m(xs) / tot:.0%})")
    bins = [("0", 0, 0), ("+1", 1, 1), ("+2", 2, 2), ("+3..5", 3, 5), ("+6..20", 6, 20), ("+21..150", 21, 150),
            ("> 150", 151, 10 ** 9)]
    for how in ("cutoff", "разлок"):
        xs = by_how.get(how, [])
        if not xs:
            continue
        print(f"  {how}: блок победителя от вступления раунда — " + hist([(x["dt"], x["prem"]) for x in xs], bins))
        lived = [x for x in xs if x["life"]]
        print(f"    без следующего раунда в логах (вне базы): {len(xs) - len(lived)}, ${m(xs) - m(lived):,.0f}")
        if lived:
            obs = m([x for x in lived if x["dt"] <= NEAR]) / max(m(lived), 1e-9)
            base = sum(x["prem"] * min(1.0, (NEAR + 1) / x["life"]) for x in lived) / max(m(lived), 1e-9)
            print(f"    ≤ {NEAR} блоков: факт {obs:.0%} денег против {base:.0%} при случайном блоке жизни раунда "
                  f"(жизнь раунда p50 по деньгам {wq([(x['life'], x['prem']) for x in lived], .5)} блоков)")
        near = [x for x in xs if x["dt"] <= NEAR]
        if not near:
            continue
        tips = [(x["tip"], x["prem"]) for x in near if x["prem"] > 0]
        idx = [(x["idx"], x["prem"]) for x in near if x["prem"] > 0]
        print(f"    в ≤ {NEAR} блоков: {len(near)}, ${m(near):,.0f}; maxPriorityFee по деньгам p25/p50/p75 {wq(tips, .25):.0f} / "
              f"{wq(tips, .5):.0f} / {wq(tips, .75):.0f} gwei (верхняя оценка чаевых); место в блоке p50 {wq(idx, .5)}")
        big = [x for x in near if x["prem"] >= 1000]
        if big:
            bt = [(x["tip"], x["prem"]) for x in big]
            print(f"    крупные (премия ≥ $1k): {len(big)}, ${m(big):,.0f}; tip p50 {wq(bt, .5):.0f}, p75 {wq(bt, .75):.0f} gwei; "
                  "блок: " + hist([(x["dt"], x["prem"]) for x in big], bins[:5]))
        per = defaultdict(list)                 # раунд → победители
        for x in near:
            per[x["key"]].append(x)
        cnt = sorted(len(v) for v in per.values())
        print(f"    раундов с победителями {len(per)} (с одним — {sum(1 for c in cnt if c == 1)}); победителей на раунд "
              f"p50 по числу раундов {cnt[len(cnt) // 2]}, по деньгам {wq([(len(v), m(v)) for v in per.values()], .5)} (каскады)")
        by_from, by_c = defaultdict(float), defaultdict(float)
        for x in near:
            by_from[x["from"]] += x["prem"]
            by_c[x["c"]] += x["prem"]
        print("    кто берёт (EOA, доля): " + ", ".join(f"{a[:10]} {w / max(m(near), 1e-9):.0%}" for a, w in
                                                      sorted(by_from.items(), key=lambda kv: -kv[1])[:5]))
        print("    залог: " + ", ".join(f"{c} ${w:,.0f}" for c, w in sorted(by_c.items(), key=lambda kv: -kv[1])[:6]))
    late = [x for x in out if x["dt"] is not None and x["dt"] > 150]
    if late:
        print(f"  dt > 150 (не по этому раунду: процент, цена займа, старые позиции): {len(late)}, ${m(late):,.0f}")


def main() -> None:
    d, src = sys.argv[1], sys.argv[2]
    secs = sys.argv[3:] or ["consume", "unlock", "pools", "cutoff"]
    R = receipts(d)
    print(f"квитанций {len(R)}")
    for name in secs:
        {"consume": consume, "unlock": unlock, "pools": pools, "cutoff": cutoff}[name](R, *((src,) if name == "consume" else (d, src)))
        print()


if __name__ == "__main__":
    main()
