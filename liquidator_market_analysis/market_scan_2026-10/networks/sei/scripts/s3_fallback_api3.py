import json, sys
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, S
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["1329"]
c = Chain(1329, cfg, lambda m: None)
for a in ["0x7d43674e4367a74c5e57d70d34700713b9cf53f3", "0x5704669a991d62d09e1b5ee53b9947c9a84ee80b"]:
    print(a, "code", len(c.rpc("eth_getCode", [a, "latest"])) // 2)
    for s in ["description()", "latestRoundData()", "aggregator()", "typeAndVersion()", "api3ServerV1()", "dapiNameHash()",
              "getDataFeedId()", "decimals()", "proxy()", "read()", "owner()"]:
        try:
            r = c.rpc("eth_call", [{"to": a, "data": S(s)}, "latest"], tries=2)
            if r and r != "0x":
                txt = bytes.fromhex(r[130:]).rstrip(b"\0").decode(errors="ignore") if s in ("description()", "typeAndVersion()") else r[:140]
                print("  ", s, txt)
        except Exception:
            pass
    h = c.head(); n = 0; snd = set()
    for b in range(h - 2000, h, 1000):
        for x in c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b + 999), "address": a}]):
            n += 1
    print("   логов за 2000 блоков (~15 мин):", n)
