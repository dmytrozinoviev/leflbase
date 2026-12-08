#!/usr/bin/env python3
"""Фаза 1, п. 1.3 (README §12.1) — перепись бонусов ликвидации по рынкам скана: премия «по протоколу» вместо
чистки DefiLlama [0.85, 1.35] (метод HyperEVM H2, обобщён на все сети).

Премия ликвидатора = долг · ставка, где ставка берётся из контракта (latest — бонусы меняются редко):
  aave (и форки V2/V3) — пул.getConfiguration(залог): бонус (биты 32–47) − 1, минус доля протокола в бонусе
                         (биты 152–167; у V2 — 0); e-mode не учтён (у коррелированных пар бонус ниже — завышение);
  morpho               — LIF = min(1.15, 1 / (1 − 0.3·(1 − LLTV))) рынка;
  compound_v2 (форки)  — компроллер.liquidationIncentiveMantissa · (1 − cToken залога.protocolSeizeShareMantissa) − 1;
  comet                — скидка витрины d = storeFrontPriceFactor · (1 − liquidationFactor залога); ставка d / (1 − d);
  euler_v2             — потолок: maxLiquidationDiscount долгового хранилища (скидка зависит от HF) → min(DefiLlama, потолок);
  fluid, silo_v2, dolomite — нет: остаётся чистка DefiLlama (метка «llama» в сводке).
Выход: <out>/bonus.json {chainId: {ключ: ставка | null}}; сводку строит ms_report.py (колонки «по протоколу»).
Повторный запуск дописывает только сети, которых нет в bonus.json (--force — все).

    python ms_bonus.py --chains chains.json --out out [--only 10,146]
"""
import argparse
import glob
import gzip
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ms_scan import Chain, S, addr, pad, words  # noqa: E402


def key(e):
    """Ключ ставки события (тот же считает ms_report.py)."""
    p = e["protocol"]
    if p == "aave":
        return f"aave:{e['emitter']}:{e.get('coll')}"
    if p == "morpho":
        return f"morpho:{e['emitter']}:{e.get('market')}"
    if p == "compound_v2":
        return f"compound_v2:{e['emitter']}:{e.get('market2')}"
    if p == "comet":
        return f"comet:{e['emitter']}:{e.get('coll')}"
    if p == "euler_v2":
        return f"euler_v2:{e['emitter']}"
    return None


def rate(c, k):
    p, em, *rest = k.split(":")
    x = rest[0] if rest else None
    w0 = lambda r: int(r[2:66], 16)                     # noqa: E731
    if p == "aave":
        cfg = w0(c.call(em, S("getConfiguration(address)") + pad(x)))
        b, fee = (cfg >> 32) & 0xFFFF, (cfg >> 152) & 0xFFFF
        if not 10000 < b <= 13000:
            return None
        return (b / 1e4 - 1) * (1 - (fee / 1e4 if fee <= 10000 else 0))
    if p == "morpho":
        lltv = int(words(c.call(em, S("idToMarketParams(bytes32)") + x[2:]))[4], 16) / 1e18
        return min(1.15, 1 / (1 - 0.3 * (1 - lltv))) - 1 if 0 < lltv < 1 else None
    if p == "compound_v2":
        comp = c.cached(("comp", em), lambda: addr(c.call(em, S("comptroller()"))))
        inc = c.cached(("inc", comp), lambda: w0(c.call(comp, S("liquidationIncentiveMantissa()"))) / 1e18)
        try:
            share = w0(c.call(x, S("protocolSeizeShareMantissa()"))) / 1e18 if x else 0.0
        except Exception:                               # noqa: BLE001 — форк без доли протокола
            share = 0.0
        r = inc * (1 - share) - 1
        return r if 0 < r < 0.3 else None
    if p == "comet":
        sf = c.cached(("sf", em), lambda: w0(c.call(em, S("storeFrontPriceFactor()"))) / 1e18)
        lf = int(words(c.call(em, S("getAssetInfoByAddress(address)") + pad(x)))[6], 16) / 1e18
        d = sf * (1 - lf)
        return d / (1 - d) if 0 < d < 0.5 else None
    if p == "euler_v2":
        md = w0(c.call(em, S("maxLiquidationDiscount()"))) / 1e4
        return md / (1 - md) if 0 < md < 0.5 else None
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    cfgs = json.load(open(a.chains))
    path = os.path.join(a.out, "bonus.json")
    res = json.load(open(path)) if os.path.exists(path) and not a.force else {}
    only = {x for x in a.only.split(",") if x}
    lk = threading.Lock()

    def log(m):
        with lk:
            print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)

    def one(f):
        d = json.load(gzip.open(f, "rt"))
        cid = str(d["chain"])
        if (only and cid not in only) or cid in res:
            return
        keys = sorted({key(e) for e in d["events"] if key(e) and e.get("segment") != "dust"})
        c = Chain(int(cid), cfgs[cid], log)
        def safe(k):
            try:
                return k, rate(c, k)
            except Exception:                           # noqa: BLE001
                return k, "err"
        with ThreadPoolExecutor(8) as ex2:              # Base: сотни рынков Morpho — по одному вызову держало > 25 мин
            got = list(ex2.map(safe, keys))
        out = {k: (None if v == "err" else v) for k, v in got}
        err = sum(1 for _, v in got if v == "err")
        with lk:
            res[cid] = out
            json.dump(res, open(path, "w"), indent=0)
        log(f"[{d['name']}] ключей {len(keys)}, ставок {sum(v is not None for v in out.values())}, ошибок {err}")

    files = [f for f in sorted(glob.glob(f"{a.out}/*.json.gz"))       # только <chainId>.json.gz (не логи, не ordering_*)
             if os.path.basename(f).split(".")[0].isdigit() and not f.endswith(".logs.json.gz")]
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(one, files))
    log("готово")


if __name__ == "__main__":
    sys.exit(main())
