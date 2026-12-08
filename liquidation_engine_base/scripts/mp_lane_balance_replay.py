"""Реплей пролива 24.10: сколько не-Atlas премии мы перебили бы ставкой при разных балансах полос.

Модель — правила движка: ставка RT = доля × оценка / (ETH × exp_gas), не выше баланс/gas_limit − база
(`svr_shot._race_tip_pct`); полосы — по балансу, крупный приз — самой богатой (MORPHO_LANE_BY_BALANCE); несколько
выстрелов полосы в одном блоке резервируют gas_limit × maxFee каждый (пул узла считает суммарно).
Победа: наша ставка > ставки победителя (место во флешблоке — по ставке). Допущения (оптимистично): наш выстрел
успевает в кадр за триггером и цель прогрета. Atlas (в tx разлока) — недостижим, исключён."""
import json
import sys
from collections import defaultdict

ETH = 2330.0
GAS_MULT = 1.3           # MORPHO_V5_GAS_LIMIT_MULT: gas_limit = 1.3 × газ плана v5
EXP_MIN = 400_000        # газ плана 1 ноги (27.10 transmit cbETH: лимит 520k = 400k × 1.3)


# MP4 (27.10): газ НАШЕГО плана по реплею v5 (pe_callsim --any), где он известен; иначе ≈ газ победителя.
OUR_GAS = {"0xd4bdd2af": 1_703_000, "0xcb1a3e6e": 466_000}


def exp_gas(r):
    """Газ плана: наш из реплея v5, иначе ≈ газ победителя на ту же продажу; не меньше 1 ноги."""
    ours = OUR_GAS.get(r["borrower"].lower()[:10])
    return ours or max(EXP_MIN, r["gas_used_tx"] // max(1, r["n_liq_in_tx"]))
LOSS_GAS = 75_000        # MorphoSkipped при проигрыше (журнал: 73–92k)
CBETH_MKT = "0x0ca10126"

rows = [r for r in json.load(open(sys.argv[1])) if not r["atlas"]]
by_blk = defaultdict(list)
for r in rows:
    by_blk[r["blk"]].append(r)


def run(lanes, pct, only=None):
    won = gas = 0.0
    nwin = 0
    lost_big = []
    for blk, rs in by_blk.items():
        rs = sorted([r for r in rs if only is None or r["market"].startswith(only)], key=lambda r: -r["prize"])
        left = sorted(lanes, reverse=True)
        base = 2 * rs[0]["base_gwei"] if rs else 0.0
        for i, r in enumerate(rs):
            li = i % len(left)
            eg = exp_gas(r)
            gl = int(eg * GAS_MULT)
            want = pct * r["prize"] / ETH / eg * 1e9
            cap = left[li] * 1e9 / gl - base
            tip = max(0.0, min(want, cap, 300.0))
            left[li] = max(0.0, left[li] - gl * (tip + base) / 1e9)
            if tip > r["tip_gwei"]:
                won += r["prize"]
                nwin += 1
                gas += eg * (tip + r["base_gwei"]) / 1e9 * ETH
            else:
                gas += LOSS_GAS * (tip + r["base_gwei"]) / 1e9 * ETH
                if r["prize"] >= 50:
                    lost_big.append((round(r["prize"]), round(r["tip_gwei"], 2), round(tip, 2)))
    return won, nwin, gas, sorted(lost_big, reverse=True)[:4]


tot = sum(r["prize"] for r in rows)
cb = [r for r in rows if r["market"].startswith(CBETH_MKT)]
print(f"не-Atlas: {len(rows)} шт ≈${tot:,.0f}; из них cbETH/USDC {len(cb)} шт ≈${sum(r['prize'] for r in cb):,.0f}")
tips = sorted(r["tip_gwei"] for r in rows)
print("ставки победителей gwei: p50 %.2f p90 %.2f max %.1f" % (tips[len(tips) // 2], tips[int(len(tips) * .9)], tips[-1]))
need = sorted(((r["prize"], r["tip_gwei"]) for r in rows), reverse=True)[:6]
print("крупнейшие (приз, ставка победителя):", [(round(p), round(t, 2)) for p, t in need])
levels = [("BR21 25.10 ≈0.0013 × 4", [0.0015, 0.0013, 0.0012, 0.0005]),
          ("сейчас 0.0057/0.0042/0.0040/0.0010", [0.0057, 0.0042, 0.0040, 0.0010])] + \
         [(f"{b} ETH × 4", [b] * 4) for b in (0.005, 0.01, 0.02, 0.03, 0.05)] + \
         [("одна 0.02, прочие сейчас", [0.02, 0.0042, 0.0040, 0.0010]),
          ("одна 0.03, прочие сейчас", [0.03, 0.0042, 0.0040, 0.0010]),
          ("одна 0.035, прочие сейчас", [0.035, 0.0042, 0.0040, 0.0010]),
          ("0.03/0.01/0.01/0.005", [0.03, 0.01, 0.01, 0.005])]
for pct in (0.35,):
    print(f"\nдоля ставки RT = {pct}")
    print("| баланс полос | всего ETH | взяли шт | премия $ | газ $ | чистыми $ | крупные мимо (приз, его tip, наш tip) |")
    for name, lanes in levels:
        w, n, g, lb = run(lanes, pct)
        print(f"| {name} | {sum(lanes):.4f} | {n}/{len(rows)} | {w:,.0f} | {g:,.0f} | {w - g:,.0f} | {lb} |")
