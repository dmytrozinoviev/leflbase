"""AGG-LEG (16.11.2026): prebuilt KyberSwap calldata for the aggregator leg of AtlasSolverV3.

Why: the solver loses Atlas rounds on the price of the same-tx collateral sale. KyberSwap's gas-aware route
(gasInclude=true at the auction gas price) sells cbBTC through a market maker in ONE path, ≈0.3M gas, +0.1…+0.17% of
the value over our pools on 3–20 cbBTC, and the calldata stays executable for 15+ s (measured 16.11, see
ATLAS_SOLVER_STRATEGY §21). The API answers in 1.3–2 s — the whole auction window — so the calldata is built in the
background every AGG_EVERY s for a few collateral sizes; at auction time the bot takes the freshest one that fits the
round and the sim (eth_call of AtlasSolverSimV3 at the live contract address) decides if the leg pays.

Off switch: ATLAS_AGG_ENABLED=0 (default) → no thread, no API calls, plans carry an empty leg (= V1 behaviour).
Guards: router must be in ATLAS_AGG_ROUTERS and whitelisted on the live contract (routers()), entry age ≤ MAX_AGE,
an agg-bid that REVERTED on chain switches the leg off until restart (TG) — the fallback could not pay that bid.
No RPC on the hot path: one oracle read per market per minute (optimiser nodes), the rest is the Kyber API.

Env: ATLAS_AGG_ENABLED (0), ATLAS_AGG_MARKETS (cbBTC — collateral symbols), ATLAS_AGG_SIZES_USD (150000,400000,900000),
ATLAS_AGG_EVERY (6 s), ATLAS_AGG_MAX_AGE (9 s), ATLAS_AGG_SLIPPAGE_BPS (10 — AGG-SAFE: a failed leg is harmless, a bad fill is not), ATLAS_AGG_GAS_GWEI (15),
ATLAS_AGG_ROUTERS (Kyber MetaAggregationRouterV2), ATLAS_AGG_FILL (0.95 — leg ≤ this share of the predicted seized),
ATLAS_AGG_MAX_GAS (1500000 — Kyber's own gas estimate of the route; above it the entry is dropped).
Note (16.11 11:05): the one-path MM route (pmm-19) is intermittent — sometimes gasInclude returns a 12-path 7M-gas
route that is worse than our pools and reverts at once; MAX_GAS drops those (counter `heavy`).
"""
import json, threading, time, urllib.error, urllib.request

KYBER = "https://aggregator-api.kyberswap.com/base/api/v1"
KYBER_ROUTER = "0x6131b5fae19ea4f9d964eac0408e4408b66337b5"
CLIENT_ID = "atlas-agg"


def _get(url, data=None, timeout=10):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"User-Agent": "curl/8", "Content-Type": "application/json",
                                          "x-client-id": CLIENT_ID})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:   # close the socket now (fd leak 15.11)
            return json.load(r)
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        return {"http_error": code}
    except Exception as e:
        return {"error": repr(e)[:200]}


class AggBook:
    def __init__(self, env, markets, contract, oracle_price, eth_usd, tg=print):
        self.enabled = env.get("ATLAS_AGG_ENABLED") == "1"
        syms = {x.strip() for x in env.get("ATLAS_AGG_MARKETS", "cbBTC").split(",") if x.strip()}
        self.mids = [mid for mid, m in markets.items() if m["coll_sym"] in syms]
        self.markets = markets
        self.contract = contract.lower()
        self.sizes = [float(x) for x in env.get("ATLAS_AGG_SIZES_USD", "150000,400000,900000").split(",") if x.strip()]
        self.every = float(env.get("ATLAS_AGG_EVERY", "6"))
        self.max_age = float(env.get("ATLAS_AGG_MAX_AGE", "9"))
        self.slip_bps = int(env.get("ATLAS_AGG_SLIPPAGE_BPS", "10"))
        self.gas_wei = int(float(env.get("ATLAS_AGG_GAS_GWEI", "15")) * 1e9)
        self.fill = float(env.get("ATLAS_AGG_FILL", "0.95"))
        self.max_gas = int(env.get("ATLAS_AGG_MAX_GAS", "1500000"))
        self.routers = {x.strip().lower() for x in env.get("ATLAS_AGG_ROUTERS", KYBER_ROUTER).split(",") if x.strip()}
        self.oracle_price, self.eth_usd, self.tg = oracle_price, eth_usd, tg
        self.entries = {}            # mid → [entry]
        self.price = {}              # mid → (price 1e36, t)
        self.off = None if self.enabled else "ATLAS_AGG_ENABLED≠1"
        self.stats = {"built": 0, "err": 0, "http429": 0, "skipped_router": 0, "heavy": 0}
        self.lock = threading.Lock()
        self._backoff = 0.0

    # ── switch ──
    def active(self):
        return self.off is None and bool(self.mids)

    def disable(self, why):
        if self.off is None:
            self.off = why
            self.tg(f"🛑 Атлас-солвер: нога агрегатора ВЫКЛ — {why} (перезапуск сервиса включит снова, "
                    f"совсем выключить: ATLAS_AGG_ENABLED=0)")

    # ── background build ──
    def loop(self, stop):
        while not stop.is_set() and self.active():
            t0 = time.time()
            for mid in self.mids:
                try:
                    self._refresh(mid)
                except Exception as e:
                    self.stats["err"] += 1
                    print("agg", mid[:10], repr(e)[:200], flush=True)
            pause = self.every + self._backoff - (time.time() - t0)
            stop.wait(max(0.5, pause))

    def _coll_amounts(self, mid):
        m = self.markets[mid]
        p, t = self.price.get(mid, (None, 0))
        if p is None or time.time() - t > 60:
            p = self.oracle_price(m["mp"][2]); self.price[mid] = (p, time.time())
        usdc = m["mp"][0].lower() == "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
        loan_per_usd = 10**6 if usdc else 10**18 / max(self.eth_usd(), 1.0)
        return [(s, int(s * loan_per_usd * 1e36 / p)) for s in self.sizes]

    def _refresh(self, mid):
        m = self.markets[mid]
        coll, loan = m["mp"][1], m["mp"][0]
        out = []
        for usd, amt in self._coll_amounts(mid):
            if amt <= 0:
                continue
            e = self._build(coll, loan, amt)
            if e:
                e["usd"] = usd
                out.append(e)
        if out:
            with self.lock:
                old = [e for e in self.entries.get(mid, []) if time.time() - e["t"] <= self.max_age
                       and e["amt"] not in {x["amt"] for x in out}]
                self.entries[mid] = sorted(out + old, key=lambda e: e["amt"])

    def _build(self, coll, loan, amt):
        j = _get(f"{KYBER}/routes?tokenIn={coll}&tokenOut={loan}&amountIn={amt}&gasInclude=true&gasPrice={self.gas_wei}")
        if self._throttled(j):
            return None
        rs = (j.get("data") or {}).get("routeSummary")
        if not rs:
            self.stats["err"] += 1; return None
        if int(rs.get("gas") or 0) > self.max_gas:
            self.stats["heavy"] += 1; return None          # no build call for a route we would not use
        b = _get(f"{KYBER}/route/build", {"routeSummary": rs, "sender": self.contract, "recipient": self.contract,
                                          "slippageTolerance": self.slip_bps, "skipSimulateTx": True,
                                          "enableGasEstimation": False})
        if self._throttled(b):
            return None
        d = b.get("data") or {}
        router = (d.get("routerAddress") or "").lower()
        if not d.get("data") or router not in self.routers:
            self.stats["skipped_router" if d.get("data") else "err"] += 1
            return None
        self.stats["built"] += 1
        return {"amt": amt, "out": int(rs["amountOut"]), "router": router, "data": bytes.fromhex(d["data"][2:]),
                "tokenOut": loan, "gas": int(rs.get("gas") or 0), "t": time.time(),
                "paths": [[h.get("exchange") for h in r] for r in rs.get("route", [])]}

    def _throttled(self, j):
        if j.get("http_error") == 429:
            self.stats["http429"] += 1
            self._backoff = min(60.0, max(self.every, self._backoff * 2))
            return True
        if "http_error" in j or "error" in j:
            self.stats["err"] += 1
            return True
        self._backoff = max(0.0, self._backoff - 1.0)
        return False

    # ── auction time ──
    def pick(self, mid, seized_raw, k=2):
        """fresh entries that fit the round: amount ≤ FILL × predicted seized collateral, largest first"""
        if not self.active() or mid not in self.mids or seized_raw <= 0:
            return []
        now = time.time()
        with self.lock:
            es = [e for e in self.entries.get(mid, []) if now - e["t"] <= self.max_age
                  and e["amt"] <= self.fill * seized_raw]
        return sorted(es, key=lambda e: -e["amt"])[:k]

    def health(self):
        now = time.time()
        return {"on": self.active(), "off": self.off, **self.stats,
                "fresh": {self.markets[m]["coll_sym"]: [round(now - e["t"], 1) for e in self.entries.get(m, [])]
                          for m in self.mids}}
