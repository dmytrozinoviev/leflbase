#!/usr/bin/env python3
"""Разведка составных источников (kHYPE/wstHYPE/beHYPE): 20-байтные константы из байткода → что за контракты."""
import json
import re
import sys
import urllib.request

from eth_utils import keccak

R = "https://hyperliquid-rpc.publicnode.com"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}


def rpc(m, p):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(R, body, UA), timeout=30).read())
    return r.get("result")


def call(to, sig):
    try:
        return rpc("eth_call", [{"to": to, "data": "0x" + keccak(text=sig)[:4].hex()}, "latest"])
    except Exception:                                   # noqa: BLE001
        return None


for a in sys.argv[1:]:
    code = rpc("eth_getCode", [a, "latest"])[2:]
    cands = set(re.findall(r"73([0-9a-f]{40})", code)) | set(re.findall(r"7f000000000000000000000000([0-9a-f]{40})", code))
    for i in range(12):
        v = rpc("eth_getStorageAt", [a, hex(i), "latest"])
        if v and int(v, 16) and v[2:26] == "0" * 24:
            cands.add(v[26:])
    print(f"\n{a}: код {len(code)//2} байт, кандидатов: {len(cands)}")
    for c in sorted(cands):
        ad = "0x" + c
        cd = rpc("eth_getCode", [ad, "latest"])
        if not cd or cd == "0x":
            continue
        fid = call(ad, "getDataFeedId()")
        desc = call(ad, "description()")
        ds = ""
        if desc and len(desc) > 130:
            try:
                n = int(desc[66:130], 16)
                ds = bytes.fromhex(desc[130:130 + 2 * n]).decode()
            except Exception:                           # noqa: BLE001
                pass
        ad2 = call(ad, "getPriceFeedAdapter()")
        print(f"  {ad} код {len(cd)//2-1}: feed={bytes.fromhex(fid[2:66]).rstrip(bytes(1)).decode(errors='replace') if fid and len(fid)>=66 else None} "
              f"adapter={'0x'+ad2[26:66] if ad2 and len(ad2)>=66 else None} desc={ds!r}")
