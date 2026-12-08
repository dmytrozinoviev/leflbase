#!/usr/bin/env python3
"""G10 Gnosis: цена AaveOracle из цены фида (новой, из calldata transmit) — формула адаптеров и сверка с историей.

Все 9 резервов Aave V3 Gnosis держатся на 5 OCR2-фидах (G0, 15.10):
  прямо (EACAggregatorProxy):            WETH ← ETH/USD, GNO ← GNO/USD, EURe ← EUR/USD
  CAPO с курсом (PriceCapAdapterBase):   wstETH ← ETH/USD × курс (RATIO_PROVIDER 0x0064ac00), sDAI ← DAI/USD × курс sDAI
      цена = база × min(getRatio(), snapshotRatio + maxGrowthPerSec × (ts − snapshotTs)) / 10^RATIO_DECIMALS
  CAPO стейбл (PriceCapAdapterStable):   USDC, USDC.e ← USDC/USD, WXDAI ← DAI/USD;  цена = min(фид, getPriceCap())
  GHO — фиксированная 1.0.

aave_price(kind, answer, prm, ts) — то, что ядро считает в pending: answer — медиана из transmit (G7), prm —
параметры адаптера, прочитанные на последнем блоке, ts — время блока, в который попадёт transmit (последний + 5 с).
Курс sDAI растёт посекундно: getRatio() на блоке b − 1 ≠ курсу на блоке b → для sDAI курс берётся eth_call
getRatio() на b − 1 с blockOverrides.time = ts(b) (так же ядро: блок `latest`, время = latest + 5).

Сверка: события AnswerUpdated из G7 (`g7_ocr_decode.json.gz`), до --per событий на фид; прогноз на b − 1 против
AaveOracle.getAssetPrice на b (архив rpc.gnosischain.com).

    python ms_g10_gnosis_oracle_px.py --g7 g7_ocr_decode.json.gz --per 60 > g10_oracle_px.txt
"""
import argparse, gzip, json, random, sys, time, urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode
from eth_utils import keccak

RPC = "https://rpc.gnosischain.com"
ORACLE = "0xeb0a051be10228213baeb449db63719d6742f7c4"
# актив → (вид, адаптер-источник AaveOracle, агрегатор фида)
ASSETS = {
    "WETH":   ("direct", "0xa767f745331d267c7751297d982b050c93985627", "0x89baf01d6e78b1f76922096f711430db2defbba2", "0x6a023ccd1ff6f2045c3309768ead9e68f978f6e1"),
    "wstETH": ("ratio",  "0x8ee42ba520ca106294163fb8b1ffe9c6fba35507", "0x89baf01d6e78b1f76922096f711430db2defbba2", "0x6c76971f98945ae98dd7d4dfca8711ebea946ea6"),
    "GNO":    ("direct", "0x22441d81416430a54336ab28765abd31a792ad37", "0xe2cd6230a5168932a7908a97e0a84a5e76ac6854", "0x9c58bacc331c9aa871afd802db6379a98e80cedb"),
    "EURe":   ("direct", "0xab70bcb260073d036d1660201e9d5405f5829b7a", "0x0593d34ecb0b490551b8104f93735084b3e1fa49", "0xcb444e90d8198415266c6a2724b7900fb12fc56e"),
    "sDAI":   ("ratio",  "0x620424f393dd413c2f8dc2980905c4daa3619e61", "0xe034125d3c8cccaff97f498f166ff98cd839ee4c", "0xaf204776c7245bf4147c2612bf6e5972ee483701"),
    "WXDAI":  ("stable", "0x7443afe82986d7475cea0c5b04c6f1581fdace87", "0xe034125d3c8cccaff97f498f166ff98cd839ee4c", "0xe91d153e0b41518a2ce8dd3d7944fa863463a97d"),
    "USDC":   ("stable", "0x1450c4be9dd66889cddab77e5947b6166acbfae2", "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2", "0xddafbb505ad214d7b80b1f830fccc89b60fb7a83"),
    "USDC.e": ("stable", "0x1450c4be9dd66889cddab77e5947b6166acbfae2", "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2", "0x2a22f9c3b484c3629090feed35f17ff8f88f76f0"),
}


def post(m, p):
    for i in range(6):
        try:
            req = urllib.request.Request(RPC, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "g10/1"})
            r = json.loads(urllib.request.urlopen(req, timeout=20).read())
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
        except RuntimeError:
            raise
        except Exception:                               # noqa: BLE001
            time.sleep(1 + 2 * i)
    raise RuntimeError(m)


def call(to, sig, out, block, args=(), types=(), bo=None):
    p = [{"to": to, "data": "0x" + (keccak(text=sig)[:4] + encode(list(types), list(args))).hex()}, hex(block)]
    if bo:
        p += [{}, bo]                                   # stateOverrides пусто, blockOverrides
    r = post("eth_call", p)
    return decode(out, bytes.fromhex(r[2:]))[0]


def params(kind, src, block, ts_next):
    """Параметры адаптера на блоке `block` для блока со временем ts_next."""
    if kind == "ratio":
        return {"ratio": call(src, "getRatio()", ["int256"], block, bo={"time": hex(ts_next)}),
                "snap": call(src, "getSnapshotRatio()", ["uint256"], block),
                "snap_ts": call(src, "getSnapshotTimestamp()", ["uint256"], block),
                "growth": call(src, "getMaxRatioGrowthPerSecond()", ["uint256"], block),
                "dec": call(src, "RATIO_DECIMALS()", ["uint8"], block)}
    if kind == "stable":
        return {"cap": call(src, "getPriceCap()", ["int256"], block)}
    return {}


def aave_price(kind, answer, prm, ts):
    """Цена AaveOracle (8 знаков) из ответа фида `answer` — копия latestAnswer() адаптера."""
    if kind == "direct":
        return answer
    if kind == "stable":
        return min(answer, prm["cap"])
    if answer <= 0 or prm["ratio"] <= 0:
        return 0
    r = min(prm["ratio"], prm["snap"] + prm["growth"] * (ts - prm["snap_ts"]))
    return answer * r // 10 ** prm["dec"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--g7", required=True)
    ap.add_argument("--per", type=int, default=60, help="событий на фид")
    a = ap.parse_args()
    ev = json.load(gzip.open(a.g7, "rt"))
    random.seed(7)
    by = defaultdict(list)
    for r in ev:
        if "px" in r:
            by[r["agg"]].append(r)
    nblk = defaultdict(int)
    for r in ev:
        nblk[(r["blk"], r.get("agg"))] += 1
    jobs = []
    for agg, rs in by.items():
        rs = [r for r in rs if nblk[(r["blk"], agg)] == 1]    # два transmit одного фида в блоке — пропуск
        for r in random.sample(rs, min(a.per, len(rs))):
            for sym, (kind, src, fa, asset) in ASSETS.items():
                if fa == agg:
                    jobs.append((sym, kind, src, asset, r))

    def one(j):
        sym, kind, src, asset, r = j
        b = r["blk"]
        ts = int(post("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
        prm = params(kind, src, b - 1, ts)
        pred = aave_price(kind, r["px"], prm, ts)
        fact = call(ORACLE, "getAssetPrice(address)", ["uint256"], b, [asset], ["address"])
        # контроль метода: без blockOverrides (курс на b − 1, как если бы время не учли)
        naive = aave_price(kind, r["px"], dict(prm, ratio=call(src, "getRatio()", ["int256"], b - 1)), ts) if kind == "ratio" else pred
        return sym, b, pred, fact, naive

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(one, jobs))
    print(f"G10 Gnosis — цена AaveOracle из цены transmit (формула адаптеров) против getAssetPrice на блоке transmit; "
          f"{len(res)} пар актив × событие из G7 (60 сут, до {a.per} событий на фид)")
    agg = defaultdict(list)
    for s, b, p, f, n in res:
        agg[s].append((b, p, f, n))
    print(f"  {'актив':<7} {'вид':<7} {'n':>4} {'до wei':>7} {'max |Δ|, отн.':>14}   без учёта времени (курс на b−1): до wei / max |Δ|")
    for s, rows in agg.items():
        ex_ = sum(p == f for _, p, f, _ in rows)
        md = max(abs(p - f) / f for _, p, f, _ in rows)
        ex2 = sum(n == f for _, _, f, n in rows)
        md2 = max(abs(n - f) / f for _, _, f, n in rows)
        print(f"  {s:<7} {ASSETS[s][0]:<7} {len(rows):>4} {ex_:>4}/{len(rows):<3} {md:>13.2e}   {ex2}/{len(rows)} / {md2:.2e}")
        for b, p, f, _ in rows:
            if p != f:
                print(f"      ✗ блок {b}: прогноз {p} факт {f}")
                break


if __name__ == "__main__":
    main()
