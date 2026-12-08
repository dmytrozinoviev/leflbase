#!/usr/bin/env python3
"""RedStone pull для HyperEVM: пакеты гейтвея → calldata пуша адаптера (README §13).

Формат (разобран в H12 и obs_recon): calldata = updateDataFeedsValuesPartial(bytes32[] feedIds) + payload;
payload = пакеты | число пакетов (2) | метаданные | размер метаданных (3) | маркер 0x000002ed57011e0000;
пакет = точки (feedId bytes32 + значение 32 байта) | ts мс (6) | размер значения (4) | число точек (3) | подпись (65).
Значение = цена × 1e8. Адаптер требует 3 разных подписанта на фид и ts новее записанного.

    python redstone.py --rpc https://hyperliquid-rpc.publicnode.com --feeds HYPE,BTC   # проверка eth_call
"""
import argparse
import base64
import gzip
import json
import time
import urllib.request
from decimal import Decimal

from eth_abi import encode

GATEWAYS = ["https://oracle-gateway-1.a.redstone.finance", "https://oracle-gateway-2.a.redstone.finance"]
SERVICE = "redstone-primary-prod"
MARKER = bytes.fromhex("000002ed57011e0000")
SEL_PARTIAL = bytes.fromhex("b7a16251")          # updateDataFeedsValuesPartial(bytes32[])
ADAPTER_MAIN = "0xe4ae88743c3834d0c492eabc47384c84bcadc6a6"
ADAPTER_ETH = "0x24c8964338deb5204b096039147b8e8c3aea42cc"
UA = {"User-Agent": "Mozilla/5.0 radar-research", "Accept-Encoding": "gzip"}
THRESHOLD = 3


def fetch(gw=0, timeout=10):
    """Все пакеты гейтвея: {feed: [пакет…]}, время получения, размер ответа."""
    url = f"{GATEWAYS[gw % len(GATEWAYS)]}/data-packages/latest/{SERVICE}"
    t0 = time.time()
    r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
    raw = r.read()
    size = len(raw)
    if r.headers.get("Content-Encoding") == "gzip":
        raw = gzip.decompress(raw)
    return json.loads(raw), time.time(), size, time.time() - t0


def b32(s):
    return s.encode().ljust(32, b"\0")


def ser_package(p):
    pts = b""
    for dp in p["dataPoints"]:
        v = int((Decimal(str(dp["value"])) * Decimal(10 ** 8)).to_integral_value())
        pts += b32(dp["dataFeedId"]) + v.to_bytes(32, "big")
    return (pts + p["timestampMilliseconds"].to_bytes(6, "big") + (32).to_bytes(4, "big")
            + len(p["dataPoints"]).to_bytes(3, "big") + base64.b64decode(p["signature"]))


def pick(pk, feeds, n=THRESHOLD):
    """По каждому фиду — n пакетов разных подписантов с самой свежей общей меткой времени."""
    out, ts_by_feed = [], {}
    for f in feeds:
        P = pk.get(f) or []
        by_ts = {}
        for p in P:
            if len(p.get("dataPoints", [])) == 1:
                by_ts.setdefault(p["timestampMilliseconds"], {})[p["signerAddress"].lower()] = p
        good = [t for t, s in by_ts.items() if len(s) >= n]
        if not good:
            raise ValueError(f"{f}: нет {n} подписантов с одной меткой")
        t = max(good)
        out += list(by_ts[t].values())[:n]
        ts_by_feed[f] = t
    return out, ts_by_feed


def payload(packages):
    body = b"".join(ser_package(p) for p in packages)
    meta = f"{int(time.time() * 1000)}#1.0.0#data-packages-wrapper".encode()
    return body + len(packages).to_bytes(2, "big") + meta + len(meta).to_bytes(3, "big") + MARKER


def push_calldata(pk, feeds):
    packs, ts = pick(pk, feeds)
    data = SEL_PARTIAL + encode(["bytes32[]"], [[b32(f) for f in feeds]]) + payload(packs)
    return "0x" + data.hex(), ts


def price(pk, feed):
    """Медиана значений последнего полного набора пакетов фида."""
    packs, ts = pick(pk, [feed])
    v = sorted(p["dataPoints"][0]["value"] for p in packs)
    return v[len(v) // 2], ts[feed]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://hyperliquid-rpc.publicnode.com")
    ap.add_argument("--feeds", default="HYPE")
    ap.add_argument("--adapter", default=ADAPTER_MAIN)
    a = ap.parse_args()
    pk, t_got, size, rtt = fetch()
    feeds = a.feeds.split(",")
    data, ts = push_calldata(pk, feeds)
    print(f"гейтвей: {size / 1e3:.0f} КБ на проводе, {rtt * 1000:.0f} мс; метки {ts}, возраст "
          f"{ {f: round(t_got - t / 1000, 1) for f, t in ts.items()} } с; calldata {len(data) // 2 - 1} байт")
    for frm in ("0x000000000000000000000000000000000000dEaD",):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                           "params": [{"from": frm, "to": a.adapter, "data": data, "gas": hex(2_000_000)}, "latest"]}).encode()
        r = json.loads(urllib.request.urlopen(urllib.request.Request(a.rpc, body, {"Content-Type": "application/json", **UA}), timeout=20).read())
        print(f"eth_call пуша от {frm[:8]}: {'ok' if 'result' in r else r.get('error')}")
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_estimateGas",
                           "params": [{"from": frm, "to": a.adapter, "data": data}, "latest"]}).encode()
        r = json.loads(urllib.request.urlopen(urllib.request.Request(a.rpc, body, {"Content-Type": "application/json", **UA}), timeout=20).read())
        print(f"газ пуша: {int(r['result'], 16) if 'result' in r else r.get('error')}")


if __name__ == "__main__":
    main()
