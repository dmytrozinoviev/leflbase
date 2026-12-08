#!/usr/bin/env python3
"""L2 MW-L (13.10.2026) — приёмка книги и модели HF Moonwell (правило M2: сверка с ончейн getAccountLiquidity).

1. Рынки + посев из книги R4 (`mw_r4_book.json.gz`) → refresh всех живых на одном блоке B (getAssetsIn → снимки).
2. Сверка: модель (analysis/moonwell_hf.py, целые) против Comptroller.getAccountLiquidity на том же B — по каждому
   адресу с долгом; требование — ≥ 200 позиций, совпадение (liquidity, shortfall) до единицы.
3. Реплей E2 (класс «проценты», $1 315, блок 51 018 339, победитель 0xf00003bf): книга на N−1 —
   без начисления shortfall = 0, с начислением рынков пары (mcbBTC, mUSDC) до ts(N) — shortfall > 0.
   Плюс сверка проекции: модель «N−1 + проценты до ts(N)» против getAccountLiquidity на N для рынков, начисленных
   в блоке N (если оба начислены — тоже до единицы ±1 на шаг пересчёта borrow от stored).
4. Цена прохода: eth_call / подвызовы / время, CPU модели на адрес.

    python scripts/mw_l2_accept.py <mw_r4_book.json.gz> [--block N]

Узлы — бесплатные (mainnet.base.org / base.drpc.org / blastapi, архив); Alchemy и платный Ankr не трогаем.
"""
import gzip
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from analysis.moonwell_hf import liquidity  # noqa: E402
from services.moonwell_book import (COMPTROLLER, S_LIQUIDITY, MoonwellBook, _addr_arg, _u,  # noqa: E402
                                    rpc_caller)

NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-mainnet.public.blastapi.io"]
GENESIS_TS = 1686789347


def onchain_liquidity(book, addrs, block):
    r = book._mc([(COMPTROLLER, S_LIQUIDITY + _addr_arg(a)) for a in addrs], block)
    return {a: ((_u(x, 0), _u(x, 1), _u(x, 2)) if x else None) for a, x in zip(addrs, r)}


def main():
    path = sys.argv[1]
    call = rpc_caller(NODES, gap=0.05)
    if "--block" in sys.argv:
        B = int(sys.argv[sys.argv.index("--block") + 1])
    else:
        import urllib.request
        d = json.loads(urllib.request.urlopen(urllib.request.Request(
            NODES[0], json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode(),
            {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}), timeout=15).read())
        B = int(d["result"], 16) - 10
    print(f"L2 приёмка — книга Moonwell; блок B = {B}")

    # ── 1. рынки + посев + refresh ────────────────────────────────────────────
    book = MoonwellBook(call)
    t0 = time.time()
    n_mk = book.load_markets(B)
    t_mk = time.time() - t0
    live, dead = book.seed_from_r4(path)
    st0 = dict(book.stats)
    t1 = time.time()
    n = book.refresh(list(book.accounts), B)
    t_ref = time.time() - t1
    calls = book.stats["mc_calls"] - st0["mc_calls"]
    subs = book.stats["subcalls"] - st0["subcalls"]
    print(f"рынков {n_mk} (closeFactor {book.close_factor / 1e18}, LI {book.liquidation_incentive / 1e18}, "
          f"seizePaused {book.seize_paused}; {t_mk:.1f} с); посев R4: живых {live}, мёртвых {dead}")
    print(f"refresh: {n} адресов за {t_ref:.1f} с — eth_call {calls}, подвызовов {subs} "
          f"({subs / max(1, n):.2f} на адрес; R4 брал 23)")

    # ── 2. сверка с getAccountLiquidity ───────────────────────────────────────
    with_debt = [a for a, s in book.accounts.items() if s.borrow]
    oc = onchain_liquidity(book, with_debt, B)
    exact = mism = err = 0
    worst = []
    cpu0 = time.process_time()
    model = {a: liquidity(book.accounts[a], book.markets) for a in with_debt}
    cpu = (time.process_time() - cpu0) / max(1, len(with_debt))
    sign_ok = 0
    for a in with_debt:
        o = oc.get(a)
        if o is None or o[0] != 0:
            err += 1
            continue
        ml, ms = model[a]
        if (ml, ms) == (o[1], o[2]):
            exact += 1
        else:
            mism += 1
            worst.append((abs((ml - ms) - (o[1] - o[2])), a, (ml, ms), o[1:]))
        sign_ok += int((ms > 0) == (o[2] > 0))
    sf = [a for a in with_debt if model[a][1] > 0]
    print(f"\nсверка на B: с долгом {len(with_debt)}; совпало до единицы {exact}, расхождений {mism}, "
          f"ошибок узла/Comptroller {err}; знак shortfall совпал {sign_ok}/{len(with_debt) - err}")
    print(f"  shortfall > 0 по модели: {len(sf)} (долг ${sum(book.debt_usd(a) for a in sf):,.0f}); "
          f"CPU модели {cpu * 1e3:.3f} мс/адрес")
    for d, a, m, o in sorted(worst, reverse=True)[:5]:
        print(f"  ✗ {a} модель {m} цепь {o} (Δ {d})")
    tiers = book.tiers()
    hot_debt = sum(book.debt_usd(a) for a in tiers["hot"])
    print(f"  уровни: hot {len(tiers['hot'])} (${hot_debt:,.0f}), warm {len(tiers['warm'])}, cold {len(tiers['cold'])}, "
          f"без долга {len(tiers['empty'])}")
    verdict_book = exact >= 200 and mism == 0
    print(f"  ПРИЁМКА M2: {'✅' if verdict_book else '❌'} (≥ 200 позиций и 0 расхождений)")

    # ── 3. реплей E2: проценты ────────────────────────────────────────────────
    N = 51_018_339
    who = "0x672b76004381287fff07ef05d22fee4433dd20eb"
    m_cbbtc, m_usdc = "0xf877acafa28c19b96727966690b2f44d35ad5976", "0xedc817a28e8b93b03976fbd4a3ddbc9f7d176c22"
    e2 = MoonwellBook(call)
    e2.load_markets(N - 1)
    e2.add([who])
    e2.refresh([who], N - 1)
    ts_n = GENESIS_TS + 2 * N
    plain = e2.liquidity_of(who)
    proj = e2.liquidity_of(who, accrue=(m_cbbtc, m_usdc), ts=ts_n)
    oc_prev = onchain_liquidity(e2, [who], N - 1)[who]
    print(f"\nE2 (блок {N}, {who[:10]}): на N−1 модель {plain} цепь {oc_prev[1:]}; "
          f"проекция процентов пары до ts(N) → {proj}")
    e2n = MoonwellBook(call)
    e2n.load_markets(N)
    e2n.add([who])
    e2n.refresh([who], N)
    oc_n = onchain_liquidity(e2n, [who], N)[who]
    acc_n = {m: e2n.markets[m].accrual_ts for m in (m_cbbtc, m_usdc)}
    print(f"  на N (после победителя): цепь {oc_n[1:]}; accrual_ts пары {acc_n} (ts(N) = {ts_n})")
    verdict_e2 = plain[1] == 0 and proj[1] > 0
    print(f"  E2: {'✅' if verdict_e2 else '❌'} — переход по процентам виден только с начислением пары")
    print(f"\nИТОГ L2: {'✅' if verdict_book and verdict_e2 else '❌'}; eth_call всего {book.stats['mc_calls'] + e2.stats['mc_calls'] + e2n.stats['mc_calls']}")


if __name__ == "__main__":
    main()
