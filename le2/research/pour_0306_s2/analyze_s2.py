"""Сессия 2 (план сессий §4): разбор собранного на pylnist (fetch_s2.py). Без сети.

Запуск: python3 analyze_s2.py <папка сбора> <папка data/ разбора пролива> [раздел …]
Разделы (растут по мере сбора):
  consume — п.3: доля изъятого залога, которую metacall Atlas продаёт в пулы в той же tx → параметр `consume`
            роутера (в разборе 03–06.12 взят наугад: 0.4). Продажа = переводы залога в адреса, выдавшие Swap в этой tx.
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


def main() -> None:
    d, src = sys.argv[1], sys.argv[2]
    secs = sys.argv[3:] or ["consume"]
    R = receipts(d)
    print(f"квитанций {len(R)}")
    if "consume" in secs:
        consume(R, src)


if __name__ == "__main__":
    main()
