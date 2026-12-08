#!/usr/bin/env python3
"""MW-R0 (12.10.2026): метаданные Moonwell Base для пакета MW-R → mw_meta.json.

По каждому из рынков Comptroller.getAllMarkets(): базовый актив и знаки, CF, фид оракула (getFeed(symbol)), обёртка ли
(priceFeed()), сырой прокси и его агрегатор (typeAndVersion: OCR2 / DualAggregator), параметры обёртки, паузы,
кэш/долги. Плюс проверка ts(b) = GENESIS + 2b и темп getLogs Tenderly (30 окон).

    python mw_r0_meta.py
"""
import json
import os
import time

from mw_common import (CMP, ORA, WETH, GENESIS_TS, LOG_NODES, S, call, chain, p32, word, HERE)

c = chain()


def try_call(to, data, b="latest"):
    try:
        return call(c, to, data, b, tries=4)
    except Exception:                                   # noqa: BLE001 — revert / нет метода
        return None


def addr(r):
    return "0x" + r[-40:] if r and len(r) >= 66 and int(r[2:66], 16) else None


def sstr(r):
    if not r or len(r) < 130:
        return None
    try:
        n = word(r, 1)
        return bytes.fromhex(r[130:130 + 2 * n]).decode()
    except Exception:                                   # noqa: BLE001
        return bytes.fromhex(r[2:66]).rstrip(b"\0").decode(errors="ignore")


def enc_str(s):
    return "0" * 62 + "20" + hex(len(s))[2:].rjust(64, "0") + s.encode().hex().ljust(64, "0")


hd = int(c.rpc("eth_blockNumber", []), 16)
ts_hd = c.ts(hd)
print(f"голова {hd}, ts {ts_hd}, формула {GENESIS_TS + 2 * hd} → {'OK' if ts_hd == GENESIS_TS + 2 * hd else 'РАСХОДИТСЯ'}")

r = call(c, CMP, S("getAllMarkets()"))
n = word(r, 1)
markets = ["0x" + r[2 + 64 * (2 + i) + 24: 2 + 64 * (3 + i)] for i in range(n)]
glob = {
    "closeFactor": word(call(c, CMP, S("closeFactorMantissa()")), 0) / 1e18,
    "liquidationIncentive": word(call(c, CMP, S("liquidationIncentiveMantissa()")), 0) / 1e18,
    "seizeGuardianPaused": bool(word(call(c, CMP, S("seizeGuardianPaused()")), 0)),
    "transferGuardianPaused": bool(word(call(c, CMP, S("transferGuardianPaused()")), 0)),
    "head": hd,
}
print("Comptroller:", glob)
out = []
for m in markets:
    und = addr(try_call(m, S("underlying()"))) or WETH
    sym = sstr(try_call(und, S("symbol()")))
    dec = word(try_call(und, S("decimals()")), 0)
    msym = sstr(try_call(m, S("symbol()")))
    mk = try_call(CMP, S("markets(address)") + p32(m))
    cf = word(mk, 1) / 1e18 if mk else None
    feed = addr(try_call(ORA, S("getFeed(string)") + enc_str(sym)))
    raw = addr(try_call(feed, S("priceFeed()"))) if feed else None
    rec = {"m": m, "msym": msym, "und": und, "sym": sym, "dec": dec, "cf": cf, "feed": feed, "wrapper": raw is not None}
    proxy = raw or feed
    if raw:
        rec["maxRoundDelay"] = word(try_call(feed, S("maxRoundDelay()")), 0)
        rec["liquidatorFeeBps"] = word(try_call(feed, S("liquidatorFeeBps()")), 0)
        rec["cachedRoundId"] = word(try_call(feed, S("cachedRoundId()")), 0)
    rec["proxy"] = proxy
    agg = addr(try_call(proxy, S("aggregator()"))) if proxy else None
    rec["aggregator"] = agg
    rec["agg_type"] = sstr(try_call(agg, S("typeAndVersion()"))) if agg else None
    rec["feed_type"] = sstr(try_call(feed, S("typeAndVersion()"))) if feed else None
    rec["feed_desc"] = sstr(try_call(feed, S("description()"))) if feed else None
    rec["borrowPaused"] = bool(word(try_call(CMP, S("borrowGuardianPaused(address)") + p32(m)) or "0x" + "0" * 64, 0))
    rec["mintPaused"] = bool(word(try_call(CMP, S("mintGuardianPaused(address)") + p32(m)) or "0x" + "0" * 64, 0))
    rec["cash"] = word(try_call(m, S("getCash()")), 0)
    rec["totalBorrows"] = word(try_call(m, S("totalBorrows()")), 0)
    rec["protocolSeizeShare"] = word(try_call(m, S("protocolSeizeShareMantissa()")) or "0x" + "0" * 64, 0) / 1e18
    px = try_call(ORA, S("getUnderlyingPrice(address)") + p32(m))
    rec["px"] = word(px, 0) / 10 ** (36 - dec) if px else None
    out.append(rec)
    print(f"{msym:10s} {m[:10]} {sym:8s} dec {dec:2d} CF {cf} feed {feed} {'обёртка' if raw else '—'} "
          f"agg {rec['agg_type']} cash {rec['cash'] / 10 ** dec:,.2f} px {rec['px']}")

# темп getLogs Tenderly: 30 окон подряд на каждом узле
lo = hd - 200_000
for u in LOG_NODES:
    t0, ok, err = time.time(), 0, 0
    for k in range(30):
        try:
            c.rpc("eth_getLogs", [{"fromBlock": hex(lo + k * 1000), "toBlock": hex(lo + k * 1000 + 999),
                                   "address": markets}], nodes=[u], tries=1, timeout=30)
            ok += 1
        except Exception:                               # noqa: BLE001
            err += 1
    print(f"getLogs {u}: 30 окон за {time.time() - t0:.1f} с, ok {ok}, ошибок {err}")
json.dump({"global": glob, "markets": out}, open(os.path.join(HERE, "mw_meta.json"), "w"), indent=1)
print("→ mw_meta.json")
