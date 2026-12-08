#!/usr/bin/env python3
"""G9 Gnosis: пути выхода AaveLiquidatorV5 на текущей ликвидности (флеш + свопы залог → долг).

Флеш: свободная ликвидность резервов пула Aave (премия FLASHLOAN_PREMIUM_TOTAL) и балансы Balancer V2 Vault
(комиссия ProtocolFeesCollector, пауза Vault). Выход: котировки на `latest` по шагам, которые умеет контракт —
HOP_V3_POOL (QuoterV2 через state override: на Gnosis квотера Uniswap V3 нет; байткод QuoterV2 Ethereum с
подменой адреса фабрики на e32f7dd7, init code hash совпадает) и HOP_CURVE (`get_dy`). Шаги цепочки котируются
последовательно, каждый на своём пуле. Потеря = 1 − ценность выхода / ценность входа по ценам AaveOracle;
сравнивается с бонусом ликвидации залога.

Curve EURe/x3CRV `0x056c6c5e` — крипто-пул (exchange(uint256, uint256, …)), а x3CRV — LP 3pool: HOP_CURVE
(exchange(int128, int128, …)) его не пройдёт; котируется справочно x3CRV → EURe (цена x3CRV = virtual price 3pool) —
это путь через HOP_AGGREGATOR / новый шаг.

    python ms_g9_gnosis_exit.py > g9_exit.txt
"""
import json, sys, time, urllib.request

from eth_abi import decode, encode
from eth_utils import keccak

RPC = "https://rpc.gnosischain.com"
ETH_RPC = "https://ethereum-rpc.publicnode.com"
QUOTER_ETH = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
F_ETH, F_GNOSIS = "1f98431c8ad98523631ae4a59f267346ea31f984", "e32f7dd7e3f098d518ff19a22d5f028e076489b1"
Q = "0x00000000000000000000000000000000000a0001"   # адрес подставного квотера
POOL = "0xb50201558B00496A145fE76f7424749556E326D8"
VAULT = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"
T = {"WETH": "0x6a023ccd1ff6f2045c3309768ead9e68f978f6e1", "wstETH": "0x6c76971f98945ae98dd7d4dfca8711ebea946ea6",
     "GNO": "0x9c58bacc331c9aa871afd802db6379a98e80cedb", "WXDAI": "0xe91d153e0b41518a2ce8dd3d7944fa863463a97d",
     "EURe": "0xcb444e90d8198415266c6a2724b7900fb12fc56e", "sDAI": "0xaf204776c7245bf4147c2612bf6e5972ee483701",
     "USDC.e": "0x2a22f9c3b484c3629090feed35f17ff8f88f76f0", "USDC": "0xddafbb505ad214d7b80b1f830fccc89b60fb7a83",
     "x3CRV": "0x1337bedc9d22ecbe766df105c9623922a27963ec"}
DEC = {"USDC.e": 6, "USDC": 6}
# шаги: ("v3", пул) — токены и комиссия читаются из пула; ("curve", пул, i, j); ("curve_c", пул, i, j) — крипто-пул, справочно
V3 = {"GNO/USDC.e 0.3%": "0x777d8fdce12499ae2d66520865811eee8c7de679", "GNO/USDC.e 0.05%": "0xd66b7d88b5ee120524945e7bf4759a3f8602144a",
      "wstETH/GNO 0.3%": "0x38954fab337e695737a305331d81494bed5f87ea", "wstETH/GNO 0.05%": "0x46f2da8a69a150390a87db78e7aad8572c564963",
      "wstETH/sDAI 0.05%": "0xe8a249626d3f3b876b887c30a3355513cb3fa9e4", "USDC.e/sDAI 0.01%": "0x5a2fb66e66b2af7f1c2f71c6c695492faab2e587",
      "wstETH/WETH 0.05%": "0xbeb0a58e627fee7afc795ee9baaf9e4c934913d7", "USDC.e/WXDAI 0.01%": "0xf5e40cc12f69121b0329c256a99f4ab3ebdfaa2e",
      "USDC.e/EURe 0.05%": "0xc87442b49d6b18facfb8c95483fbea67c1bb96ce"}
CURVE_SDAI = "0x4a053d86bcccdfb6f85c46b38c5873129212dc1f"      # 0 USDC.e, 1 sDAI
CURVE_WST = "0x85d62ba914912803588fcd5a722483235b785263"       # 0 WETH, 1 wstETH
CURVE_EURE = "0x056c6c5e684cec248635ed86033378cc444459b0"      # крипто-пул (uint256 i, j): 0 EURe, 1 x3CRV
POOL3 = "0x7f90122bf0700f9e7e1f688fe926940e8839f353"           # 3pool WXDAI/USDC/USDT, LP = x3CRV
BONUS = {}                                                      # из конфигурации резервов

ROUTES = [  # (залог, долг, название, шаги [(вид, адрес|имя, токен_вход, токен_выход, i, j)])
    ("GNO", "USDC.e", "V3 0.3% напрямую", [("v3", "GNO/USDC.e 0.3%", "GNO", "USDC.e")]),
    ("GNO", "USDC.e", "V3 0.05% напрямую", [("v3", "GNO/USDC.e 0.05%", "GNO", "USDC.e")]),
    ("GNO", "USDC.e", "→wstETH→sDAI→Curve", [("v3", "wstETH/GNO 0.3%", "GNO", "wstETH"), ("v3", "wstETH/sDAI 0.05%", "wstETH", "sDAI"),
                                            ("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0)]),
    ("GNO", "WXDAI", "→USDC.e 0.3%→WXDAI 0.01%", [("v3", "GNO/USDC.e 0.3%", "GNO", "USDC.e"), ("v3", "USDC.e/WXDAI 0.01%", "USDC.e", "WXDAI")]),
    ("GNO", "EURe", "→USDC.e 0.3%→EURe 0.05%", [("v3", "GNO/USDC.e 0.3%", "GNO", "USDC.e"), ("v3", "USDC.e/EURe 0.05%", "USDC.e", "EURe")]),
    ("WETH", "USDC.e", "→wstETH Curve→sDAI→Curve", [("curve", CURVE_WST, "WETH", "wstETH", 0, 1), ("v3", "wstETH/sDAI 0.05%", "wstETH", "sDAI"),
                                                  ("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0)]),
    ("WETH", "USDC.e", "→wstETH V3→sDAI→Curve", [("v3", "wstETH/WETH 0.05%", "WETH", "wstETH"), ("v3", "wstETH/sDAI 0.05%", "wstETH", "sDAI"),
                                               ("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0)]),
    ("wstETH", "USDC.e", "→sDAI→Curve", [("v3", "wstETH/sDAI 0.05%", "wstETH", "sDAI"), ("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0)]),
    ("wstETH", "WXDAI", "→sDAI→Curve→WXDAI 0.01%", [("v3", "wstETH/sDAI 0.05%", "wstETH", "sDAI"), ("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0),
                                                   ("v3", "USDC.e/WXDAI 0.01%", "USDC.e", "WXDAI")]),
    ("sDAI", "USDC.e", "Curve", [("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0)]),
    ("sDAI", "USDC.e", "V3 0.01%", [("v3", "USDC.e/sDAI 0.01%", "sDAI", "USDC.e")]),
    ("sDAI", "EURe", "Curve→USDC.e→EURe 0.05%", [("curve", CURVE_SDAI, "sDAI", "USDC.e", 1, 0), ("v3", "USDC.e/EURe 0.05%", "USDC.e", "EURe")]),
    ("USDC.e", "EURe", "V3 0.05%", [("v3", "USDC.e/EURe 0.05%", "USDC.e", "EURe")]),
    ("x3CRV", "EURe", "справочно: Curve крипто-пул", [("curve_c", CURVE_EURE, "x3CRV", "EURe", 1, 0)]),
]
SIZES = (1_000, 10_000, 50_000, 100_000, 300_000)


def post(url, m, p):
    for i in range(6):
        try:
            req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "g9/1"})
            r = json.loads(urllib.request.urlopen(req, timeout=20).read())
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
        except RuntimeError:
            raise
        except Exception:                               # noqa: BLE001
            time.sleep(1 + i)
    raise RuntimeError(f"{m}: узел не ответил")


def S(sig):
    return keccak(text=sig)[:4]


def call(to, sig, types=(), args=(), out=None, override=None, block="latest"):
    data = "0x" + (S(sig) + encode(list(types), list(args))).hex()
    p = [{"to": to, "data": data}, block] + ([override] if override else [])
    r = post(RPC, "eth_call", p)
    return decode(out, bytes.fromhex(r[2:])) if out else r


def dec(sym):
    return DEC.get(sym, 18)


def main():
    code = post(ETH_RPC, "eth_getCode", [QUOTER_ETH, "latest"]).lower()
    assert code.count(F_ETH) == 3, "байткод QuoterV2 изменился"
    ov = {Q: {"code": code.replace(F_ETH, F_GNOSIS)}}
    blk = int(post(RPC, "eth_blockNumber", []), 16)
    block = hex(blk)
    prov = call(POOL, "ADDRESSES_PROVIDER()", out=["address"], block=block)[0]
    ORACLE = call(prov, "getPriceOracle()", out=["address"], block=block)[0]
    px = {s: call(ORACLE, "getAssetPrice(address)", ["address"], [a], ["uint256"], block=block)[0] / 1e8 for s, a in T.items() if s != "x3CRV"}
    px["x3CRV"] = call(POOL3, "get_virtual_price()", out=["uint256"], block=block)[0] / 1e18
    for s in ("GNO", "WETH", "wstETH", "sDAI", "USDC.e", "WXDAI", "EURe"):
        cfg = call(POOL, "getConfiguration(address)", ["address"], [T[s]], ["uint256"], block=block)[0]
        BONUS[s] = max(0, ((cfg >> 32) & 0xFFFF) / 1e4 - 1)   # 0 — не залог
    v3meta = {}
    for nm, a in V3.items():
        v3meta[nm] = call(a, "fee()", out=["uint24"], block=block)[0]

    def hop(h, amt):
        kind = h[0]
        if kind == "v3":
            _, nm, ti, to = h
            r = call(Q, "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
                     ["(address,address,uint256,uint24,uint160)"], [(T[ti], T[to], amt, v3meta[nm], 0)],
                     ["uint256", "uint160", "uint32", "uint256"], ov, block)
            return r[0]
        _, pool, ti, to, i, j = h
        it = "uint256" if kind == "curve_c" else "int128"
        return call(pool, f"get_dy({it},{it},uint256)", [it, it, "uint256"], [i, j, amt], ["uint256"], block=block)[0]

    print(f"G9 Gnosis — пути выхода AaveLiquidatorV5 на блоке {blk:,} ({time.strftime('%F %H:%M UTC', time.gmtime())})")
    print("цены AaveOracle: " + ", ".join(f"{s} ${p:,.4g}" for s, p in px.items()))
    print("бонус ликвидации: " + ", ".join(f"{s} {b:.1%}" if b else f"{s} не залог" for s, b in BONUS.items()))

    print("\nФлеш (свободно сейчас):")
    prem = call(POOL, "FLASHLOAN_PREMIUM_TOTAL()", out=["uint128"], block=block)[0]
    paused = call(VAULT, "getPausedState()", out=["bool", "uint256", "uint256"], block=block)[0]
    fc = call(VAULT, "getProtocolFeesCollector()", out=["address"], block=block)[0]
    bfee = call(fc, "getFlashLoanFeePercentage()", out=["uint256"], block=block)[0] / 1e16
    print(f"  {'токен':<8} {'пул Aave':>14} {'Balancer':>12}   (Aave премия {prem / 100:.2f}%, Balancer {bfee:.2f}%, Vault на паузе: {paused})")
    for s in ("GNO", "WETH", "wstETH", "sDAI", "USDC.e", "WXDAI", "EURe", "USDC"):
        w = post(RPC, "eth_call", [{"to": POOL, "data": "0x" + (S("getReserveData(address)") + encode(["address"], [T[s]])).hex()}, block])
        at = "0x" + w[2 + 64 * 8 + 24:2 + 64 * 9]
        a_ = call(T[s], "balanceOf(address)", ["address"], [at], ["uint256"], block=block)[0] / 10 ** dec(s) * px[s]
        b_ = call(T[s], "balanceOf(address)", ["address"], [VAULT], ["uint256"], block=block)[0] / 10 ** dec(s) * px[s]
        print(f"  {s:<8} ${a_:>13,.0f} ${b_:>11,.0f}")

    print("\nВыход: потеря против цен AaveOracle при продаже залога на $X (— нет котировки / пусто); бонус залога в скобках")
    print(f"  {'залог → долг':<16} {'путь':<34} " + " ".join(f"{'$' + format(x, ','):>9}" for x in SIZES))
    for c, d, nm, hops in ROUTES:
        cells = []
        for usd in SIZES:
            amt = int(usd / px[c] * 10 ** dec(c))
            try:
                for h in hops:
                    amt = hop(h, amt)
                loss = 1 - amt / 10 ** dec(d) * px[d] / usd
                cells.append(f"{loss:>8.2%}" if loss < 0.995 else "    пусто")
            except Exception:                           # noqa: BLE001
                cells.append("       —")
        print(f"  {c + ' → ' + d:<16} {nm[:34]:<34} " + " ".join(f"{x:>9}" for x in cells) + (f"   ({BONUS[c]:.1%})" if BONUS.get(c) else ""))


if __name__ == "__main__":
    main()
