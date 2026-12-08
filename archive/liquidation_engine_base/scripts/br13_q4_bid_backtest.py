#!/usr/bin/env python3
"""BR13 Q4 (разбор 07.10): что взял бы выстрел по времени в раундах C при политике ставки движка.

Вход — probe.jsonl пробника `br13_atlas_unlock_study.py`. Только stdlib, без RPC.

Модель (как BR0 §5.11, по всем событиям C):
  • наша ставка за газ = pct × 0.9 × приз / ETH ÷ ожидаемый газ (лимит / 1.3), потолок GAS_TIP_MAX 300 gwei;
  • урезка под баланс полосы (G5): ≤ 0.95 × баланс / лимит газа − 0.005 gwei базы;
  • полосы: крупнейший приз раунда — самой богатой полосе и т.д.;
  • выигрыш: rel = 0 — наша ставка выше ставки фактического победителя в N*; rel > 0 — победитель пришёл позже N*,
    в N* за позицию никто не боролся → берём при любой ненулевой ставке;
  • лимит газа плана v5 по призу: < $50 — 1.066M (2 ноги), < $500 — 1.612M, иначе 1.8M (журнал прода 07.10);
    `gasf` — множитель газа (0.5 = план вдвое легче, как у лидера 0x0d35bdf9: 0.4–0.8M).
Ограничения: соперники статичны (не отвечают на нашу ставку); цель считается видимой движку (оценка сверху).

    python3 scripts/br13_q4_bid_backtest.py ~/probes/br13_20261007_1149/probe.jsonl
"""
import bisect
import json
import sys
import time

rows = [json.loads(line) for line in open(sys.argv[1])]
R = [r for r in rows if "cls" in r]
weth = sorted((r["ev_blk"], r["answer"]) for r in R if r["assets"] == ["WETH"])
wb = [b for b, _ in weth]
C = [r for r in R if r["cls"] == "C"]
LANES_NOW = [0.0049, 0.0018, 0.0015, 0.0014, 0.0006]     # балансы полос прода 07.10, ETH


def eth_at(blk):
    return weth[max(bisect.bisect_right(wb, blk) - 1, 0)][1]


def run(pct, lanes, gasf=1.0, skip_day=None):
    wins = won = cost = 0.0
    for r in C:
        if skip_day and time.strftime("%m-%d", time.gmtime(r["ts"])) == skip_day:
            continue
        eth = eth_at(r["ev_blk"])
        evs = sorted([x for x in r["liqs"] if x["rel"] >= 0], key=lambda x: -(x["prem_usd"] or 0))
        for i, x in enumerate(evs[:len(lanes)]):
            p = x["prem_usd"] or 0
            gl = (1_066_000 if p < 50 else 1_612_000 if p < 500 else 1_800_000) * gasf
            tip = min(300e9, pct * p * 0.9 / eth * 1e18 / (gl / 1.3))
            tip = max(0.0, min(tip, 0.95 * lanes[i] * 1e18 / gl - 0.005e9))
            if (x["rel"] > 0 and tip > 0) or (x["rel"] == 0 and tip > (x["tip_gwei"] or 0) * 1e9):
                wins += 1
                won += p
                cost += tip * gl / 1.3 / 1e18 * eth
    return int(wins), won, won * 0.9 - cost


print(f"раундов C {len(C)}, событий {sum(len(r['liqs']) for r in C)}, "
      f"премия ${sum(x['prem_usd'] or 0 for r in C for x in r['liqs']):,.0f}")
print("pct  газ  полоса ETH | все: побед / приз / чистыми   | без 15.09: побед / приз")
for pct in (0.15, 0.25, 0.35):
    for gasf in (1.0, 0.5):
        for lanes in (LANES_NOW, [0.1] * 5, [0.3] * 5, [0.7] * 5):
            a, b = run(pct, lanes, gasf), run(pct, lanes, gasf, "09-15")
            print(f"{pct:.2f} ×{gasf:.1f} {lanes[0]:>7} | {a[0]:3d} ${a[1]:8,.0f} ${a[2]:8,.0f} | {b[0]:3d} ${b[1]:7,.0f}")
