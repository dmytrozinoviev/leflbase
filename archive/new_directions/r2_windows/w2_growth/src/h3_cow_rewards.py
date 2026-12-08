"""H3 ч.2: награда за выигранный аукцион CoW по выборке settle за последние часы.

performance reward (до потолка) = сумма счетов победителей − referenceScore победителя (docs.cow.fi rewards).
Счёт — в wei нативного токена сети. Потолок (β × протокольная комиссия аукциона) из API не виден, поэтому сумма — верхняя
граница исполнительской награды; консистентность и котировки — отдельные бюджеты из той же выручки.

    python3 h3_cow_rewards.py [base|arbitrum] [часов=6] [выборка=300] [ETH_USD=…]
"""
import json
import random
import sys
import time
import collections
import urllib.request

from h3_cow_solvers import CHAINS, SETTLEMENT, T_SETTLEMENT, rpc

API = {"base": "https://api.cow.fi/base/api/v2", "arbitrum": "https://api.cow.fi/arbitrum_one/api/v2",
       "mainnet": "https://api.cow.fi/mainnet/api/v2"}


def get(url):
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"user-agent": "radar"})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(2 + 3 * attempt)
        except Exception:  # noqa: BLE001
            time.sleep(2 + 3 * attempt)
    return None


def main():
    chain = sys.argv[1] if len(sys.argv) > 1 else "base"
    hours = float(sys.argv[2]) if len(sys.argv) > 2 else 6
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 300
    eth_usd = float(sys.argv[4]) if len(sys.argv) > 4 else 0
    c = CHAINS[chain]
    head = int(rpc(c["rpc"], "eth_blockNumber", []), 16)
    span = {"arbitrum": 200000, "mainnet": 2000}.get(chain, 10000)
    per_h = int(3600 * span / (int(rpc(c["rpc"], "eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
                               - int(rpc(c["rpc"], "eth_getBlockByNumber", [hex(head - span), False])["timestamp"], 16)))
    frm = head - int(hours * per_h)
    txs, a = [], frm
    while a <= head:
        b = min(a + c["chunk"] - 1, head)
        txs += [l["transactionHash"] for l in rpc(c["rpc"], "eth_getLogs", [{
            "address": SETTLEMENT, "fromBlock": hex(a), "toBlock": hex(b), "topics": [T_SETTLEMENT]}])]
        a = b + 1
    txs = sorted(set(txs))
    print(f"{chain}: settle-tx за {hours} ч: {len(txs)}; выборка {min(n, len(txs))}", flush=True)
    random.seed(1)
    sample = random.sample(txs, min(n, len(txs)))
    reward = collections.Counter()
    wins = collections.Counter()
    bidders = collections.Counter()
    nsol = []
    seen_auctions = set()
    for i, tx in enumerate(sample):
        d = get(f"{API[chain]}/solver_competition/by_tx_hash/{tx}")
        if not d or d["auctionId"] in seen_auctions:
            continue
        seen_auctions.add(d["auctionId"])
        sols = [s for s in d["solutions"] if not s.get("filteredOut")]
        nsol.append(len({s["solverAddress"] for s in sols}))
        for s in sols:
            bidders[s["solverAddress"]] += 1
        winners = [s for s in sols if s.get("isWinner")]
        total = sum(int(s["score"]) for s in winners)
        for w in {s["solverAddress"] for s in winners}:
            ref = int(d.get("referenceScores", {}).get(w, 0) or 0)
            reward[w] += max(0, total - ref)
            wins[w] += 1
        time.sleep(0.15)
    k = len(seen_auctions)
    scale = len(txs) / max(1, len(sample)) * 24 / hours  # → в сутки
    tot = sum(reward.values()) / 1e18
    print(f"аукционов {k}; решений (разных солверов) на аукцион: медиана "
          f"{sorted(nsol)[len(nsol) // 2] if nsol else 0}, среднее {sum(nsol) / max(1, len(nsol)):.1f}")
    print(f"сумма (счёт − reference) по выборке: {tot:.5f} натив; → ≈ {tot * scale:.4f}/сут"
          + (f" ≈ ${tot * scale * eth_usd:,.0f}/сут (верхняя граница до потолка)" if eth_usd else ""))
    print("солвер, побед, ставок, доля награды, ≈/сут")
    for w, v in reward.most_common(15):
        usd = f" ${v / 1e18 * scale * eth_usd:,.0f}" if eth_usd else ""
        print(f"  {w} {wins[w]:>4} {bidders[w]:>4} {100 * v / max(1, sum(reward.values())):5.1f}% "
              f"{v / 1e18 * scale:.5f}{usd}")
    print(f"ставили, но не выиграли ни разу: {len([b for b in bidders if not wins[b]])}")


if __name__ == "__main__":
    main()
