"""LEFT4 (13.11, полное ревью): во что обходится «ложный страж головы» цепочки LEFT и что дают цели дальше 40-й.

Модель — как scripts/left_replay_sim.py (наши условные tx в блоке Atlas по своей ставке; чужие со ставкой выше — раньше),
плюс правила прода LEFT3: куски по ценности, ставка следующей ≤ предыдущей. Режимы на ложный страж куска:
  chain   — как в проде: кусок не включён → nonce за ним стоят, цепочка мертва;
  skip    — верхняя граница: кусок пропущен, следующие живы (как будто у каждого куска свой nonce);
  noguard — кусок без стража: ложится всегда, взятые цели контракт пропускает (газ G0 + G1 × взятых; пустой — G_EMPTY).
usage: left_replay_order.py rounds.jsonl [rounds2.jsonl …]
"""
import json
import sys

ETH = 2000.0
BASE_GWEI = 0.005
KEEP = 0.95
G0, G1, G_EMPTY = 250_000, 75_000, 120_000


def limit_gas(n: int, legs_gas: int = 400_000) -> int:
    return int(0.8 * (500_000 + 60_000 * n) + 1.3 * legs_gas)


def plan_round(r: dict, chunk: int, max_n: int, pct: float, bal: float, min_prize: float, gas_frac: float = 0.625,
               use: float = 0.9) -> list:
    left = [t for t in r["left"] if "tx" in t]
    targets = sorted([t for t in left if t["prize"] >= min_prize], key=lambda t: -t["prize"])[:max_n]
    chunks = [targets[i:i + chunk] for i in range(0, len(targets), chunk)]
    plan, prev, spent = [], None, 0.0
    for ch in sorted(chunks, key=lambda c: -sum(t["prize"] for t in c)):
        p = sum(t["prize"] for t in ch)
        lim = limit_gas(len(ch))
        want = pct * p / ETH * 1e9 / (lim * gas_frac)
        room = (bal * use - spent) * 1e9 / lim - 4 * BASE_GWEI        # CB: бюджет цепочки на исполнение
        tip = min(want, room)
        if prev is not None:
            tip = min(tip, prev)                                      # LEFT3: ставка следующей ≤ предыдущей
        if tip < 1.0:
            break
        if p < 2.0 * lim * 0.5 * (tip + BASE_GWEI) / 1e9 * ETH:       # VTP окупаемость
            break
        plan.append((ch, tip))
        prev = tip
        spent += lim * (tip + 4 * BASE_GWEI) / 1e9
    return plan


def play(r: dict, plan: list, mode: str) -> tuple:
    left = [t for t in r["left"] if "tx" in t]
    net = gas_t = 0.0
    taken: set = set()
    for ch, tip in plan:
        before = {t["borrower"] for t in left if t["blk"] == r["blk"] and t["tip_gwei"] > tip}
        guard_false = ch[-1]["borrower"] in before
        if guard_false and mode == "chain":
            break
        if guard_false and mode == "skip":
            continue
        won = [t for t in ch if t["borrower"] not in before and t["borrower"] not in taken]
        taken |= {t["borrower"] for t in won}
        g = (G0 + G1 * len(won)) if won else G_EMPTY
        gas_usd = g * (tip + BASE_GWEI) / 1e9 * ETH
        net += KEEP * sum(t["prize"] for t in won) - gas_usd
        gas_t += gas_usd
    return net, gas_t


def main() -> int:
    rounds = [json.loads(line) for f in sys.argv[1:] for line in open(f, encoding="utf-8") if line.strip()]
    seen, rr = set(), []
    for r in rounds:
        if r["blk"] not in seen:
            seen.add(r["blk"])
            rr.append(r)
    print(f"раундов {len(rr)}, остатков ${sum(t['prize'] for r in rr for t in r['left']):,.0f}")
    for bal in (0.20, 0.40):
        print(f"\nполоса {bal:.2f} ETH, chunk 8, pct 0.35 — нетто / газ (режим × целей)")
        for max_n in (40, 80, 120):
            row = []
            for mode in ("chain", "skip", "noguard"):
                n = g = 0.0
                for r in rr:
                    pl = plan_round(r, 8, max_n, 0.35, bal, 5.0)
                    a, b = play(r, pl, mode)
                    n += a
                    g += b
                row.append(f"{mode} ${n:,.0f}/${g:,.0f}")
            print(f"  max {max_n:>3}: " + " | ".join(row))
    print("\nпо раундам (0.20, max 40): chain → skip → noguard")
    for r in rr:
        pl = plan_round(r, 8, 40, 0.35, 0.20, 5.0)
        v = [play(r, pl, m)[0] for m in ("chain", "skip", "noguard")]
        if any(abs(x) > 1 for x in v):
            print(f"  {r['blk']}: tx {len(pl)} ставки {[round(t, 1) for _, t in pl]} → "
                  + " / ".join(f"${x:,.0f}" for x in v))
    return 0


if __name__ == "__main__":
    sys.exit(main())
