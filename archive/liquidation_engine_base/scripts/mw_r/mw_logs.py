#!/usr/bin/env python3
"""MW-R (12.10.2026): единый проход логов Moonwell Base за окно ресёрча → mw_logs.json.gz (база для R1, R2, R3, R5).

Адреса: все mToken (Mint/Redeem/Borrow/RepayBorrow/LiquidateBorrow/Reserves*), все обёртки (PriceUpdatedEarlyAndLiquidated),
агрегаторы сырых фидов под обёртками и под композитами (AnswerUpdated: OCR2 и DualAggregator). Окна по 1000 блоков на
Tenderly, чекпоинт — перезапуск продолжит.

    python mw_logs.py [lo_block] [hi_block]        # по умолчанию 10.07.2026 00:00 UTC (48426126) → голова
"""
import sys
from collections import Counter

from mw_common import EV, EV_NAME, LOGS_PATH, chain, iter_logs, load_meta, scan_logs

c = chain()
meta = load_meta()
lo = int(sys.argv[1]) if len(sys.argv) > 1 else 48426126
hi = int(sys.argv[2]) if len(sys.argv) > 2 else int(c.rpc("eth_blockNumber", []), 16)
addrs = set()
for m in meta["markets"]:
    addrs.add(m["m"])
    if m["wrapper"]:
        addrs.add(m["feed"])
    if m.get("aggregator"):
        addrs.add(m["aggregator"])
# агрегатор BTC/USD под LBTC совпадает с cbBTC; ETH/USD под LST — с WETH (проверено в R0)
addrs = sorted(addrs)
print(f"окно {lo}..{hi} ({(hi - lo) * 2 / 86400:.1f} сут), адресов {len(addrs)}, окон {(hi - lo) // 1000 + 1}", flush=True)
n, missing = scan_logs(c, lo, hi, addrs, list(EV.values()), LOGS_PATH, threads=2)
cnt, by = Counter(), Counter()
for l in iter_logs():
    cnt[EV_NAME.get(l["t"][0], "?")] += 1
    by[(l["a"], EV_NAME.get(l["t"][0], "?"))] += 1
print(f"логов {n}, потерянных окон {len(missing)}")
for k, v in cnt.most_common():
    print(f"  {k:32s} {v:8d}")
sym = {m["m"]: m["sym"] for m in meta["markets"]}
sym.update({m["feed"]: "обёртка " + m["sym"] for m in meta["markets"] if m["wrapper"]})
sym.update({m["aggregator"]: "агр. " + m["sym"] for m in meta["markets"] if m.get("aggregator")})
print("по адресам (топ-40):")
for (a, e), v in by.most_common(40):
    print(f"  {sym.get(a, a):22s} {e:32s} {v:7d}")
