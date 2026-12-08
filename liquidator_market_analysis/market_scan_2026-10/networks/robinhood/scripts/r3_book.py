#!/usr/bin/env python3
"""R3 Robinhood: книга Morpho wsNET/USDG — заёмщики (Borrow/SupplyCollateral), позиции, HF по цене оракула,
кривая удара по цене NET (оракул = 0.9 × TWAP NET/USDG × индекс sNET → линеен по NET) и выход: продажа изъятого NET
в пулы NET/USDG (V2-формула, резервы после удара), налог NET 5% не считаем — победители делают unstake прямо в пул.

Модель удара: NET и спот, и TWAP падают на s (TWAP догоняет — в крах 09.2026 так и было, R1d). Ликвидируемо — HF < 1;
Morpho Blue: close factor нет, изымается весь залог до долг × LIF; премия = погашено × (LIF − 1).
"""
import json
import math
import sys

sys.path.insert(0, ".")
from eth_abi import decode, encode                                  # noqa: E402
from eth_utils import keccak                                       # noqa: E402

from r1_census import call, rpc                                    # noqa: E402

M = "0x9d53d5e3bd5e8d4cbfa6db1ca238aea02e651010"
ID = "0xaa586d26a6fe62d9c0f0948fede6e2130500ac7a655587447e2d4a37e6330589"
ORACLE = "0xcde9599059f8ae6d6b9f33a0af7877827ec75f16"
WS = "0x63c12667638f2ae6fc6ae09b43d98ec84a8586ea"
USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
NET = "0xca9c78dd337a67f6e0077f65f5e9218719d30edf"
PAIR = "0x59f95461e68e0c77605299791e1449f175165b54"
LIQ_TX = "0x63986a9f1d123b4c2bc55ccc3cb0a048bccf44f4a9eb952c5461a826ca71f75a"   # своп и в пул 0x8366…
LLTV = 0.625
LIF = min(1.15, 1 / (1 - 0.3 * (1 - LLTV)))
T_BORROW = "0x" + keccak(text="Borrow(bytes32,address,address,address,uint256,uint256)").hex()
T_SUPC = "0x" + keccak(text="SupplyCollateral(bytes32,address,address,uint256)").hex()


def users():
    hd = int(rpc("eth_blockNumber", []), 16)
    us = set()
    for lo in range(1, hd + 1, 10_000_000):
        for t in (T_BORROW, T_SUPC):
            for lg in rpc("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(min(lo + 9_999_999, hd)), "address": M,
                                           "topics": [t, ID]}]):
                us.add("0x" + lg["topics"][2][-40:])
    return sorted(us), hd


def pool2():
    """Второй пул NET из квитанции ликвидации: адрес, токены, резервы/ликвидность."""
    rc = rpc("eth_getTransactionReceipt", [LIQ_TX])
    a = next(lg["address"] for lg in rc["logs"] if lg["address"].lower().startswith("0x8366a39c"))
    p = {"addr": a, "token0": call(a, "token0()", types=["address"]), "token1": call(a, "token1()", types=["address"]),
         "fee": call(a, "fee()", types=["uint24"]), "liquidity": call(a, "liquidity()", types=["uint128"]),
         "slot0": call(a, "slot0()", types=["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]),
         "getReserves": call(a, "getReserves()", types=["uint112", "uint112", "uint32"]),
         "usdg_bal": call(USDG, "balanceOf(address)", a[2:].rjust(64, "0"), ["uint256"]),
         "net_bal": call(NET, "balanceOf(address)", a[2:].rjust(64, "0"), ["uint256"])}
    return p


def v2_out(q, x, y, fee=0.003):
    q *= 1 - fee
    return y * q / (x + q)


def main():
    us, hd = users()
    st = call(M, "market(bytes32)", ID[2:], ["uint128"] * 6)
    tba, tbs = st[2], st[3]
    px = call(ORACLE, "price()", types=["uint256"])                 # USDG(6) за 1 wsNET(18), масштаб 1e36
    s2n = call(WS, "wsToSNet(uint256)", hex(10 ** 18)[2:].rjust(64, "0"), ["uint256"]) / 1e9   # NET за 1 wsNET
    res = []
    print(f"адресов в событиях {len(us)} — позиции по одному (Multicall3 на сети нет, темп 1.2 с)", flush=True)
    for u in us:
            pos = call(M, "position(bytes32,address)", ID[2:] + u[2:].rjust(64, "0"), ["uint256", "uint128", "uint128"])
            if not pos:
                continue
            ss, bs, coll = pos
            debt = bs * tba / tbs / 1e6 if tbs else 0
            cval = coll * px / 1e36 / 1e6
            if debt < 1 and coll == 0:
                continue
            res.append({"user": u, "debt": debt, "coll_ws": coll / 1e18, "coll_usd_oracle": cval,
                        "hf": (cval * LLTV / debt) if debt else None})
    res.sort(key=lambda r: -r["debt"])
    R = call(PAIR, "getReserves()", types=["uint112", "uint112", "uint32"])
    ru, rn = R[0] / 1e6, R[1] / 1e9                                 # token0 USDG, token1 NET
    p2 = pool2()
    spot = ru / rn
    oracle_net = px / 1e36 * 1e12 / s2n                            # USDG за NET по оракулу
    D = sum(r["debt"] for r in res)
    print(f"блок {hd:,}; заёмщиков с позицией {len(res)} (адресов в событиях {len(us)}); долг {D:,.0f} USDG "
          f"(рынок {tba / 1e6:,.0f}); LLTV {LLTV}, LIF {LIF:.4f}")
    print(f"цена: оракул {px / 1e36 * 1e12:,.2f} USDG/wsNET = {oracle_net:,.2f}/NET (1 wsNET = {s2n:.4f} NET); "
          f"спот пула {spot:,.2f}/NET; пул USDG {ru:,.0f} / NET {rn:,.2f}")
    print(f"пул 2: {json.dumps(p2, default=str)}")
    hfs = [r for r in res if r["hf"] is not None]
    for lim in (1.05, 1.1, 1.25, 1.5, 2.0):
        print(f"  долг при HF < {lim}: {sum(r['debt'] for r in hfs if r['hf'] < lim):,.0f}")
    print("крупнейшие:")
    for r in res[:12]:
        print(f"  {r['user']} долг {r['debt']:>10,.0f} залог {r['coll_ws']:>8.3f} wsNET (${r['coll_usd_oracle']:>10,.0f}) HF {r['hf'] or 0:.3f}")
    print("\nудар по NET | ликвидируемо долг | премия (LIF) | NET к продаже | выручка в пул 1 после удара | чистыми | плохой долг")
    curve = []
    for s in (0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50):
        k = 1 - s
        rep = prem = ws = bad = 0.0
        for r in hfs:
            cv = r["coll_usd_oracle"] * k
            if cv * LLTV < r["debt"]:
                rp = min(r["debt"], cv / LIF)
                rep += rp
                prem += rp * (LIF - 1)
                ws += rp * LIF / (px / 1e36 * 1e12 * k)
                bad += max(0.0, r["debt"] - cv / LIF)
        q = ws * s2n
        x, y = rn / math.sqrt(k), ru * math.sqrt(k)                    # пул после удара s (арбитраж)
        got = v2_out(q, x, y)
        curve.append({"shock": s, "repay": rep, "premium": prem, "net_sell": q, "proceeds": got, "net": got - rep, "bad_debt": bad})
        print(f"  −{s:.0%} | {rep:>12,.0f} | {prem:>10,.0f} | {q:>10,.2f} | {got:>12,.0f} | {got - rep:>+10,.0f} | {bad:>10,.0f}")
    json.dump({"block": hd, "users": res, "pair": {"usdg": ru, "net": rn}, "pool2": p2, "oracle_net": oracle_net, "spot": spot,
               "ws_to_net": s2n, "curve": curve}, open("r3_book.json", "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
