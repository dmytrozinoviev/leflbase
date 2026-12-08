"""LEFT (13.11): повтор политики «остатки Atlas сверх потолка — первыми в цепочке VT6» на данных left_replay_fetch.py.

Модель раунда: наши условные tx LEFT стоят в пуле до metacall, условие разлока истинно сразу после него → исполняются
в блоке Atlas (B) по своей ставке. Чужие tx в B со ставкой выше нашей — раньше нас (их цели потеряны), остальные чужие
(ниже в B и все в B+1…) — после нас. Цепочка LEFT: куски по CHUNK целей (крупнейшие первыми), у каждого страж на САМОЙ
МЕЛКОЙ своей цели; страж ложен (её взяли раньше) → кусок не включается и цепочка дальше стоит (nonce).
Ставка куска = PCT × приз куска / ожидаемый газ (лимит × GAS_FRAC), потолок — баланс полосы на лимит (× USE) и CAP.
Режим vts2: если в раунде стоит VTS2 (её ставка VTS2_GWEI), LEFT впереди неё обязан держать ставку ≥ VTS2 — иначе
ставит VTS2 впереди (как сейчас, LEFT мертвы). Окупаемость: приз ≥ PAYBACK × газ взятой (лимит × 0.5) по ставке.
Взятая tx: газ = G0 + G1 × целей (калибровка по 446 tx конкурентов 06–13.11), выручка = KEEP × призы.

usage: left_replay_sim.py left_rounds.jsonl
"""
import json
import sys

ETH = 2200.0
BASE_GWEI = 0.005
KEEP = 0.95
G0, G1 = 250_000, 75_000


def limit_gas(n: int, legs_gas: int = 400_000) -> int:
    return int(0.8 * (500_000 + 60_000 * n) + 1.3 * legs_gas)


def simulate(rounds: list, chunk: int, max_n: int, pct: float, bal: float, min_prize: float, cap_gwei: float,
             vts2_gwei: float | None, payback: float = 2.0, use: float = 0.9, gas_frac: float = 0.625,
             verbose: bool = False) -> dict:
    tot = {"net": 0.0, "won": 0.0, "gas": 0.0, "rounds_won": 0, "txs": 0, "skipped_rounds": 0, "left_gross": 0.0}
    for r in rounds:
        left = [t for t in r["left"] if "tx" in t]
        tot["left_gross"] += sum(t["prize"] for t in left)
        targets = sorted([t for t in left if t["prize"] >= min_prize], key=lambda t: -t["prize"])[:max_n]
        chunks = [targets[i:i + chunk] for i in range(0, len(targets), chunk)]
        plan = []
        for ch in chunks:
            p = sum(t["prize"] for t in ch)
            lim = limit_gas(len(ch))
            want = pct * p / ETH * 1e9 / (lim * gas_frac)
            room = bal * use * 1e9 / lim - 4 * BASE_GWEI
            tip = min(want, room, cap_gwei)
            if vts2_gwei is not None:
                if room < vts2_gwei:
                    break                                    # полоса не держит ставку VTS2 на этом лимите
                tip = max(tip, vts2_gwei)
            cost_exp = lim * 0.5 * (tip + BASE_GWEI) / 1e9 * ETH
            if p < payback * cost_exp:
                break                                        # дальше куски мельче — тоже не окупятся
            plan.append((ch, tip))
        if not plan:
            tot["skipped_rounds"] += 1
            continue
        taken = set()
        r_net = 0.0
        for ch, tip in plan:
            # кто в блоке Atlas со ставкой выше нашей — раньше нас
            before = {t["borrower"] for t in left if t["blk"] == r["blk"] and t["tip_gwei"] > tip}
            smallest = ch[-1]["borrower"]
            if smallest in before:
                break                                        # страж ложен → кусок не включён, цепочка стоит
            won = [t for t in ch if t["borrower"] not in before and t["borrower"] not in taken]
            taken |= {t["borrower"] for t in won}
            gas_used = G0 + G1 * len(won)
            gas_usd = gas_used * (tip + BASE_GWEI) / 1e9 * ETH
            gross = KEEP * sum(t["prize"] for t in won)
            r_net += gross - gas_usd
            tot["won"] += gross
            tot["gas"] += gas_usd
            tot["txs"] += 1
        tot["net"] += r_net
        tot["rounds_won"] += 1 if r_net > 0 else 0
        if verbose:
            print(f"  {r['blk']}: остатков {len(left)} ${sum(t['prize'] for t in left):,.0f} → tx {len(plan)} "
                  f"ставки {[round(t, 1) for _, t in plan]} нетто ${r_net:,.0f}")
    return tot


def main() -> int:
    rounds = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
    print(f"раундов {len(rounds)}, остатков ${sum(t['prize'] for r in rounds for t in r['left']):,.0f}")
    print("\nсетка (без VTS2 впереди): chunk max_n pct bal → нетто / выручка / газ / tx")
    best = None
    for chunk in (4, 8, 12, 20):
        for max_n in (8, 20, 40):
            for pct in (0.2, 0.35, 0.5):
                for bal in (0.30, 0.35, 0.40):
                    s = simulate(rounds, chunk, max_n, pct, bal, 5.0, 3000.0, None)
                    if best is None or s["net"] > best[0]["net"]:
                        best = (s, (chunk, max_n, pct, bal))
                    if bal == 0.35 and pct == 0.35:
                        print(f"  {chunk:>2} {max_n:>2} {pct:.2f} {bal:.2f} → ${s['net']:,.0f} / ${s['won']:,.0f} / "
                              f"${s['gas']:,.0f} / {s['txs']}")
    print(f"\nлучшее: {best[1]} → нетто ${best[0]['net']:,.0f}")
    for bal in (0.30, 0.35, 0.40):
        s = simulate(rounds, 8, 20, 0.35, bal, 5.0, 3000.0, None)
        print(f"баланс {bal:.2f}: нетто ${s['net']:,.0f} выручка ${s['won']:,.0f} газ ${s['gas']:,.0f} tx {s['txs']}")
    print("\nрежим «LEFT впереди VTS2 держит её ставку» (chunk 8, max 20, pct 0.35, bal 0.35):")
    for vg in (100.0, 150.0, 200.0):
        s = simulate(rounds, 8, 20, 0.35, 0.35, 5.0, 3000.0, vg)
        print(f"  VTS2 {vg:.0f} gwei → нетто ${s['net']:,.0f} tx {s['txs']} раундов без LEFT {s['skipped_rounds']}")
    print("\nпо раундам (chunk 8, max 20, pct 0.35, bal 0.35, без VTS2 впереди):")
    simulate(rounds, 8, 20, 0.35, 0.35, 5.0, 3000.0, None, verbose=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
