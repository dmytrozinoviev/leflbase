"""BR6 (2026-10-05): задержка применения раунда DualAggregator = ts(первый блок, где прокси отдаёт раунд) − ts(transmit).

Геттера cutoff у DualAggregator нет, CutoffTimeSet на Base не эмитился — значит, cutoff нового фида меряется только по
истории. Раунды с разлоком (SecondaryRoundIdUpdated в ev…ev+7) пропускаются. Результат 05.10: ZEC/USD — 21/21 за +1 блок
(cutoff ≈ 0), XRP/USD — 11/11 за +6 (10 с). Итог → config.SVR_CUTOFF_SEC_BY_ASSET.

    PYTHONPATH=. venv/bin/python scripts/br6_feed_apply_delay.py <символ> <прокси фида> <от ISO> <до ISO> <выборка>
    PYTHONPATH=. venv/bin/python scripts/br6_feed_apply_delay.py cbZEC 0xC4a161651546983083AeDDDEc5878A2eAf604890 \
        2026-09-05T00:00 2026-10-05T07:00 25
"""
import statistics
import sys

from scripts.b4a_replay_cutoff import ANSWER_UPDATED, SECONDARY_ROUND, rpc, block_of, LOGS_URL
CUT = "0xb24a681ce3399a408a89fd0c2b59dfc24bdad592b1c7ec7671cf060596c1c4d1"
URLS = [LOGS_URL, "https://base-rpc.publicnode.com", "https://mainnet.base.org"]
def st(method, params):
    for u in URLS:
        try: return rpc(u, method, params, tries=2)
        except Exception as e: last = e
    raise last
def logs(addr, a, b, step=int(__import__('os').getenv('LOGS_STEP', '10000'))):   # 22.10: Tenderly — LOGS_STEP=1000
    out = []
    for s in range(a, b + 1, step):
        out += rpc(LOGS_URL, "eth_getLogs", [{"fromBlock": hex(s), "toBlock": hex(min(b, s + step - 1)),
               "address": addr, "topics": [[ANSWER_UPDATED, SECONDARY_ROUND, CUT]]}]) or []
    return out
def rid(proxy, blk):
    r = st("eth_call", [{"to": proxy, "data": "0xfeaf968c"}, hex(blk)])
    return int(r[2:66], 16) & ((1 << 64) - 1)
def ts(blk): return int(st("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
sym, proxy, a_iso, b_iso, sample = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
agg = "0x" + st("eth_call", [{"to": proxy, "data": "0x245a7bfc"}, "latest"])[-40:]
a, b = block_of(a_iso), block_of(b_iso)
L = logs(agg, a, b)
ans = [l for l in L if l["topics"][0] == ANSWER_UPDATED]
unl = {int(l["blockNumber"], 16) for l in L if l["topics"][0] == SECONDARY_ROUND}
cut = [l for l in L if l["topics"][0] == CUT]
print(f"{sym} agg={agg} blocks {a}…{b}: rounds={len(ans)} unlocks={len(unl)} CutoffTimeSet={len(cut)}",
      [(int(c['blockNumber'],16), int(c['data'],16)) for c in cut])
step = max(1, len(ans) // sample)
delays, unlocked = [], 0
for l in ans[::step]:
    ev = int(l["blockNumber"], 16); rnd = int(l["topics"][2], 16)
    if any(ev <= u <= ev + 7 for u in unl):
        unlocked += 1; continue
    first = None
    for k in range(0, 8):
        if rid(proxy, ev + k) >= rnd:
            first = ev + k; break
    if first is None:
        print(f"  round {rnd} ev={ev}: not applied within 7 blocks"); continue
    d = ts(first) - ts(ev)
    delays.append(d)
    print(f"  round {rnd} ev={ev} applied +{first-ev} blk = {d}s")
if delays:
    print(f"{sym}: n={len(delays)} (skipped unlock {unlocked}) delay s: min={min(delays)} p50={statistics.median(delays)} max={max(delays)}")
