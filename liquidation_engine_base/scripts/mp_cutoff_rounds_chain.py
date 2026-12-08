"""Премия ликвидаций Morpho в раундах Dual, применённых по cutoff (N*…N*+1), по цепи.
Премия = repaid × (LIF − 1), LIF = min(1.15, 1/(0.3·LLTV + 0.7)) — формула Morpho Blue; LLTV и
loanToken рынка из idToMarketParams (неизменяемы). Цена долга: стейблы = 1, прочие — помечены.
argv: файл «дата актив N*» (из verify тени)."""
import collections
import json
import sys
import urllib.error
import urllib.request

RPC = "https://mainnet.base.org"
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
LOAN = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6, 1.0),
        "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": ("EURC", 6, 1.16),
        "0x4200000000000000000000000000000000000006": ("WETH", 18, None)}
ETH_USD = {"2026-10-08": 2450.0, "2026-10-12": 2500.0, "2026-10-13": 2500.0, "2026-10-15": 2400.0,
           "2026-10-18": 2450.0, "2026-10-22": 2400.0, "2026-10-24": 2330.0, "2026-10-27": 2630.0}
ATLAS = "0x583dcfef"   # EP Atlas (в caller при выигрыше аукциона)


def rpc(method, params):
    import time
    for i in range(8):
        url = (RPC, "https://base-rpc.publicnode.com")[i % 2]
        try:
            return _rpc1(url, method, params)
        except urllib.error.HTTPError:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("rpc failed")


def _rpc1(url, method, params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"content-type": "application/json", "user-agent": "Mozilla/5.0"})
    r = json.loads(urllib.request.urlopen(req, timeout=20).read())
    if "error" in r:
        raise RuntimeError(r["error"])
    return r["result"]


_mp = {}
_sym = {}
_txto = {}
FEED = {k: v.lower() for k, v in {
    "WETH": "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70", "cbBTC": "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F",
    "tBTC": "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F", "AAVE": "0xAAEbc0287EC3BF3fe56fCA1E4bcC793b219De551",
    "cbADA": "0x34cD971a092d5411bD69C10a5F0A7EEF72C69041", "cbDOGE": "0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57",
    "cbXRP": "0x9f0C1dD78C4CBdF5b9cf923a549A201EdC676D34", "SOL": "0x975043adBb80fc32276CbF9Bbcfd4A601a12462D",
    "cbZEC": "0xC4a161651546983083AeDDDEc5878A2eAf604890", "cbLTC": "0x206a34e47093125fbf4C75b7c7E88b84c6A77a69",
    "cbHYPE": "0xAdB55eF366459c94a318Af2b05A44EEe463f8e63"}.items()}
_ofeeds = {}


def oracle_feeds(oracle):
    """Фиды MorphoChainlinkOracleV2 (BASE_FEED_1/2, QUOTE_FEED_1/2); не V2 — пусто."""
    if oracle not in _ofeeds:
        fs = set()
        for sel in ("0xf50a4718", "0xdc53858c", "0x56095e11", "0xacfbd39e"):
            try:
                out = rpc("eth_call", [{"to": oracle, "data": sel}, "latest"])
                if out and len(out) >= 66:
                    fs.add("0x" + out[-40:].lower())
            except Exception:
                pass
        _ofeeds[oracle] = fs
    return _ofeeds[oracle]


def symbol(tok):
    if tok not in _sym:
        out = rpc("eth_call", [{"to": tok, "data": "0x95d89b41"}, "latest"])[2:]
        try:
            ln = int(out[64:128], 16)
            _sym[tok] = bytes.fromhex(out[128:128 + 2 * ln]).decode()
        except Exception:
            _sym[tok] = tok[:10]
    return _sym[tok]


def tx_to(h):
    if h not in _txto:
        _txto[h] = (rpc("eth_getTransactionByHash", [h]).get("to") or "").lower()
    return _txto[h]


def market(mid):
    if mid not in _mp:
        out = rpc("eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"])[2:]
        words = [out[i:i + 64] for i in range(0, len(out), 64)]
        loan = "0x" + words[0][-40:]
        coll = "0x" + words[1][-40:]
        lltv = int(words[4], 16) / 1e18
        oracle = "0x" + words[2][-40:]
        _mp[mid] = (loan.lower(), lltv, oracle_feeds(oracle), symbol(coll))
    return _mp[mid]


rows = [l.split() for l in open(sys.argv[1]) if l.strip()]
day = collections.defaultdict(lambda: [0, 0.0, 0, collections.Counter()])
atl = collections.Counter()
seen_log = set()
for d, asset, n in rows:
    n = int(n)
    logs = rpc("eth_getLogs", [{"fromBlock": hex(n), "toBlock": hex(n + 1), "address": MORPHO, "topics": [T_LIQ]}])
    for lg in logs:
        if (lg["transactionHash"], lg["logIndex"]) in seen_log:
            continue
        seen_log.add((lg["transactionHash"], lg["logIndex"]))
        mid = lg["topics"][1]
        caller = "0x" + lg["topics"][2][-40:]
        repaid = int(lg["data"][2:66], 16)
        loan, lltv, feeds, csym = market(mid)
        if FEED.get(asset) not in feeds:
            continue
        if tx_to(lg["transactionHash"]).startswith(ATLAS):
            day[d][3]["ATLAS"] += 0
            atl[d] += 1
            continue
        sym, dec, px = LOAN.get(loan, (loan[:10], 18, None))
        if sym == "WETH":
            px = ETH_USD.get(d, 2450.0)
        if px is None:
            day[d][2] += 1
            continue
        lif = min(1.15, 1 / (0.3 * lltv + 0.7))
        prem = repaid / 10 ** dec * px * (lif - 1)
        day[d][0] += 1
        day[d][1] += prem
        day[d][3][caller[:10]] += prem
tot = 0.0
for d in sorted(day):
    n, p, unk, by = day[d]
    tot += p
    top = ", ".join(f"{k} ${v:.0f}" for k, v in by.most_common(3))
    print(f"{d}: не-Atlas ликвидаций {n} (Atlas {atl[d]}), премия ≈${p:.2f}, без цены долга {unk}; топ: {top}")
print(f"итого ≈${tot:.2f}")
