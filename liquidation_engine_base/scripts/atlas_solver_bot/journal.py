"""Solver journal + Telegram pushes (ATLAS-SOLVER, 14.11.2026) — everything the solver does, visible in TG and to
the le-base bot (/solver, /bonds, /solver_bids read data/atlas_solver_state.json).

Files (in /opt/le-base/data, not touched by deploys):
  atlas_solver_state.json  — config, health (WS, book, optimiser), bonds, counters per UTC day and all-time, last 30
                             rounds with outcome — rewritten atomically on every change;
  atlas_solver_bids.jsonl  — one line per bid sent and one per resolved outcome.
Pushes:
  📤 round bid (both parallel auctions of a round in one message) · 👀 round with capacity but no bid (why) ·
  ✅ won (bid, WETH/USDC to owner, gas) · ❌ our op reverted (gas from bond) · 🥈 lost (winner's bid vs ours) ·
  ⚪ round not settled with our bid · ⚠️ submit error / WS silent / bond < gas liability / handler error ·
  🟢 start · 🛑 stop by bond loss · 🗓 daily summary 00:00 UTC.
Outcome: ~20 s after the auction deadline window the metacall carrying the userOpHash is found on chain
(SolverTxResult logs of the EntryPoint in [deadline − 1100, deadline − 900]); our contract = topic1 (solverTo).
"""
import json, os, threading, time, urllib.parse, urllib.request
from report import find_metacall
import sim as S

ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LIAB_GAS = 8_500_000          # metacall gas Atlas reserves against the winner's bond (user 0.5M + dApp 2M + solver 6M)


class Journal:
    def __init__(self, root, cfg, tg):
        self.dir = os.path.join(root, "data")
        self.on_agg_fail = None          # AGG-LEG: callback(msg) when a bid with the aggregator leg reverted
        os.makedirs(self.dir, exist_ok=True)
        self.state_p = os.path.join(self.dir, "atlas_solver_state.json")
        self.bids_p = os.path.join(self.dir, "atlas_solver_bids.jsonl")
        self.tg = tg
        self.lock = threading.RLock()
        old = {}
        if os.path.exists(self.state_p):
            try:
                old = json.load(open(self.state_p))
            except Exception:
                old = {}
        self.s = {
            "cfg": cfg, "started": time.time(), "pid": os.getpid(),
            "health": {"last_ws_msg": 0, "ws_connected": False, "book": {}, "opt_t": 0, "ws_silent_pushed": False},
            "bonds": old.get("bonds", {}), "bond0": None, "live_ok": cfg.get("live"),
            "day": old.get("day") if old.get("day", {}).get("date") == time.strftime("%Y-%m-%d", time.gmtime()) else self._new_day(),
            "total": old.get("total", self._zero()),
            "rounds": old.get("rounds", [])[-30:],
        }
        self.pending = {}             # round key → {"bids": [...], "t": first bid t, "pushed": bool}
        self.save()

    @staticmethod
    def _zero():
        return {"auctions": 0, "mapped": 0, "with_cap": 0, "rounds_bid": 0, "bids": 0, "wins": 0, "fails": 0,
                "lost": 0, "not_settled": 0, "profit_eth": 0.0, "profit_usd": 0.0, "gas_eth": 0.0, "bid_eth": 0.0}

    def _new_day(self):
        d = self._zero(); d["date"] = time.strftime("%Y-%m-%d", time.gmtime()); return d

    def save(self):
        with self.lock:
            tmp = self.state_p + ".tmp"
            json.dump(self.s, open(tmp, "w"), indent=1, default=str)
            os.replace(tmp, self.state_p)

    def bump(self, k, v=1):
        with self.lock:
            self._roll_day()
            self.s["day"][k] = self.s["day"].get(k, 0) + v
            self.s["total"][k] = self.s["total"].get(k, 0) + v

    def _roll_day(self):
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if self.s["day"].get("date") != today:
            d = self.s["day"]
            self.tg(f"🗓 Атлас-солвер, сутки {d.get('date')} UTC: аукционов {d['auctions']} (наших рынков {d['mapped']}), "
                    f"с ёмкостью {d['with_cap']}, раундов со ставкой {d['rounds_bid']} (ставок {d['bids']}); "
                    f"побед {d['wins']}, проигрышей {d['lost']}, откатов {d['fails']}, не сыграло {d['not_settled']}; "
                    f"профит {d['profit_eth']:.4f} ETH ≈ ${d['profit_usd']:,.0f}, газ {d['gas_eth']:.4f} ETH; "
                    f"бонд {self.bond_total():.4f} ETH")
            self.s["day"] = self._new_day()

    def bond_total(self):
        return sum(v.get("bonded", 0) for v in self.s["bonds"].values())

    def log_bid(self, rec):
        with open(self.bids_p, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    # ── auction flow ──
    def auction(self, mapped):
        self.bump("auctions")
        if mapped:
            self.bump("mapped")

    def round_key(self, rec):
        return f"{rec['aggregator']}:{rec['medianPrice']}"

    def capacity_seen(self, rec):
        """called for every auction with a positive capacity; bids are added by bid_sent; push after 2.5 s"""
        key = self.round_key(rec)
        with self.lock:
            p = self.pending.get(key)
            first = p is None
            if first:
                p = self.pending[key] = {"t": time.time(), "bids": [], "skips": [], "rec": rec, "pushed": False}
                self.bump("with_cap")
        if first:
            threading.Timer(2.5, self._push_round, args=(key,)).start()
        return p

    def bid_sent(self, rec):
        p = self.capacity_seen(rec)
        with self.lock:
            p["bids"].append(rec)
            self.bump("bids")
            self.bump("bid_eth", rec["bid_eth"])
        self.log_bid({"kind": "bid", **{k: rec.get(k) for k in (
            "t_recv", "auction_id", "userOpHash", "aggregator", "medianPrice", "deadline", "best_mid", "best_route",
            "cap_weth", "bid_eth", "gas_eth", "exp_profit_usd", "signer", "t_signed", "submit")}})

    def skipped(self, rec, why):
        p = self.capacity_seen(rec)
        with self.lock:
            p["skips"].append(why)

    def _push_round(self, key):
        with self.lock:
            p = self.pending.get(key)
            if not p or p["pushed"]:
                return
            p["pushed"] = True
            r = p["rec"]
        m = r.get("coll") or "?"
        if p["bids"]:
            self.bump("rounds_bid")
            b = max(p["bids"], key=lambda x: x["bid_eth"])
            self.tg(f"📤 Ставка Atlas: {m} · ликвидаций {r.get('n')} · долг ${r.get('repaid_usd', 0):,.0f}\n"
                    f"ёмкость {b['cap_weth']:.4f} ETH → ставка {b['bid_eth']:.4f} ETH (маржа {r.get('margin', 0):.1%}), "
                    f"газ ≈{b['gas_eth']:.4f}, ожид. профит ≈${b['exp_profit_usd']:,.0f}\n"
                    f"аукционов {len(p['bids'])} · маршрут {b.get('best_route')} · подпись за {b.get('t_signed', 0):.2f} с")
            rnd = {"key": key, "t": p["t"], "coll": m, "n": r.get("n"), "cap_weth": b["cap_weth"],
                   "agg": any("+kyb" in (x.get("best_route") or "") for x in p["bids"]),
                   "bid_eth": b["bid_eth"], "exp_profit_usd": b["exp_profit_usd"],
                   "userOpHashes": [x["userOpHash"] for x in p["bids"]],
                   "deadlines": [x["deadline"] for x in p["bids"]], "outcome": "pending"}
            with self.lock:
                self.s["rounds"] = (self.s["rounds"] + [rnd])[-30:]
            self.save()
            threading.Timer(25, self._resolve, args=(rnd, 0)).start()
        else:
            cap_usd = r.get("cap_weth", 0) * r.get("eth_usd", 0)
            if cap_usd >= r.get("seen_push_usd", 50):
                why = ", ".join(sorted(set(p["skips"]))) or "?"
                self.tg(f"👀 Раунд без ставки: {m} · ликвидаций {r.get('n')} · ёмкость {r['cap_weth']:.4f} ETH "
                        f"(${cap_usd:,.0f}) — {why}")
            self.save()
        with self.lock:
            self.pending.pop(key, None)

    # ── outcome ──
    def _resolve(self, rnd, attempt):
        try:
            res = None
            for h, dl in zip(rnd["userOpHashes"], rnd["deadlines"]):
                mc = find_metacall(h, dl)
                if mc:
                    res = mc; break
            if not res:
                if attempt < 4:
                    threading.Timer(30, self._resolve, args=(rnd, attempt + 1)).start(); return
                self._done(rnd, "not_settled", "⚪ Раунд не сыграл с нашей ставкой: metacall с нашим userOpHash не найден "
                           f"({rnd['coll']}, ставка {rnd['bid_eth']:.4f} ETH)")
                return
            contract = self.cfg_contract().lower()
            ours = [o for o in res["ops"] if o["solver_to"].lower() == contract]
            win = max([o for o in res["ops"] if o["success"]], key=lambda o: o["bid_wei"], default=None)
            tx = res["tx"]
            if ours and ours[0]["success"]:
                got_weth, got_usdc = self._owner_flows(tx)
                eth_usd = self.eth_usd() if hasattr(self, "eth_usd") else 0
                prof_usd = got_weth * eth_usd + got_usdc
                self.bump("wins"); self.bump("profit_eth", got_weth); self.bump("profit_usd", prof_usd)
                self._done(rnd, "won", f"✅ ВЫИГРАЛИ раунд Atlas: {rnd['coll']} · ставка {ours[0]['bid_wei'] / 1e18:.4f} ETH\n"
                           f"owner получил {got_weth:.4f} WETH" + (f" + {got_usdc:,.2f} USDC" if got_usdc else "") +
                           f" ≈ ${prof_usd:,.0f}\nожидали ≈${rnd['exp_profit_usd']:,.0f} · tx {tx}", tx=tx,
                           extra={"got_weth": got_weth, "got_usdc": got_usdc})
            elif ours:
                self.bump("fails")
                if rnd.get("agg") and self.on_agg_fail:
                    # AGG-LEG guard: the leg did not execute and the fallback could not pay the bid → leg off
                    self.on_agg_fail(f"заявка с ногой агрегатора откатилась (tx {tx})")
                self._done(rnd, "failed", f"❌ Наша заявка ОТКАТИЛАСЬ в metacall: {rnd['coll']} · ставка "
                           f"{ours[0]['bid_wei'] / 1e18:.4f} ETH — газ списан с бонда"
                           + (f"; раунд взял другой ({win['bid_wei'] / 1e18:.4f} ETH)" if win else "")
                           + f"\ntx {tx}", tx=tx)
            else:
                self.bump("lost")
                wb = win["bid_wei"] / 1e18 if win else 0
                self._done(rnd, "lost", f"🥈 Проиграли раунд: {rnd['coll']} · наша ставка {rnd['bid_eth']:.4f} ETH, "
                           f"победитель {win['solver_to'][:10] if win else '—'} {wb:.4f} ETH "
                           f"({(wb / rnd['bid_eth'] - 1) * 100 if rnd['bid_eth'] else 0:+.1f}%), ёмкость была "
                           f"{rnd['cap_weth']:.4f}\ntx {tx}", tx=tx, extra={"winner_bid_eth": wb})
        except Exception as e:
            print("resolve", repr(e)[:200], flush=True)
            if attempt < 4:
                threading.Timer(30, self._resolve, args=(rnd, attempt + 1)).start()

    def _done(self, rnd, outcome, msg, tx=None, extra=None):
        with self.lock:
            for r in self.s["rounds"]:
                if r["key"] == rnd["key"] and r["t"] == rnd["t"]:
                    r["outcome"] = outcome; r["tx"] = tx; r.update(extra or {})
            if outcome == "not_settled":
                self._roll_day(); self.s["day"]["not_settled"] += 1; self.s["total"]["not_settled"] += 1
        self.log_bid({"kind": "outcome", "t": time.time(), "key": rnd["key"], "outcome": outcome, "tx": tx, **(extra or {})})
        self.save()
        self.tg(msg)
        print(msg, flush=True)

    def cfg_contract(self):
        return self.s["cfg"].get("contract", "")

    def _owner_flows(self, tx):
        rc = S.rpc("eth_getTransactionReceipt", [tx])
        c = self.cfg_contract().lower()
        weth = usdc = 0
        for l in rc["logs"]:
            if (l["topics"][0] == TRANSFER and len(l["topics"]) == 3 and ("0x" + l["topics"][1][-40:]).lower() == c
                    and ("0x" + l["topics"][2][-40:]).lower() == self.s["cfg"].get("owner", "").lower()):
                v = int(l["data"], 16)
                if l["address"].lower() == WETH.lower():
                    weth += v / 1e18
                elif l["address"].lower() == USDC:
                    usdc += v / 1e6
        return weth, usdc

    # ── health / bonds ──
    def ws_msg(self):
        h = self.s["health"]
        h["last_ws_msg"] = time.time()
        if h.get("ws_silent_pushed"):
            h["ws_silent_pushed"] = False
            self.tg("✅ Атлас-солвер: поток аукционов снова идёт")

    def check_ws(self, silent_s=300):
        h = self.s["health"]
        if h["last_ws_msg"] and time.time() - h["last_ws_msg"] > silent_s and not h["ws_silent_pushed"]:
            h["ws_silent_pushed"] = True
            self.tg(f"⚠️ Атлас-солвер: поток аукционов молчит {time.time() - h['last_ws_msg']:.0f} с")

    def bonds_update(self, rows, max_fee_wei):
        """rows = {addr: {"bonded", "unbonding", "eth"}}"""
        liab = LIAB_GAS * max_fee_wei * 1.1 / 1e18 if max_fee_wei else 0
        with self.lock:
            prev = {a: v.get("bonded", 0) for a, v in self.s["bonds"].items()}
            for a, v in rows.items():
                v["liability_eth"] = liab
                low = liab and v["bonded"] < liab
                v["low"] = bool(low)          # только для /bonds; TG — из bond_check (по реальной ставке)
                d = v["bonded"] - prev.get(a, v["bonded"])
                if abs(d) >= 0.0005:
                    self.tg(f"{'➕' if d > 0 else '➖'} Бонд {a[:10]}: {prev.get(a, 0):.4f} → {v['bonded']:.4f} ETH ({d:+.4f})")
                self.s["bonds"][a] = v
                short = self.s.get("bond_short", {}).get(a)
                if short and v["bonded"] >= short["liab"]:          # пополнили бонд выше того, чего не хватило
                    self.s["bond_short"].pop(a)
                    self.tg(f"✅ Бонд {a[:10]} пополнен: {v['bonded']:.4f} ETH ≥ газа metacall ≈{short['liab']:.4f} ETH "
                            f"(maxFee {short['fee_gwei']:.1f} gwei) — ставки снова проходят")
            self.s["bonds_t"] = time.time()
        self.save()

    def bond_check(self, addr, max_fee_wei, profit_usd):
        """BSB (18.11): вызывается при РЕАЛЬНОЙ ставке. True = бонда подписанта не хватает на газ metacall при
        maxFee этого аукциона (Atlas вернёт InsufficientEscrow). TG — один раз на вход в дефицит и один на выход
        (следующая ставка, где бонда хватает, или пополнение в bonds_update). Фон (чужие фиды) не алертит."""
        liab = LIAB_GAS * max_fee_wei * 1.1 / 1e18
        bonded = self.s["bonds"].get(addr, {}).get("bonded")
        if bonded is None:
            return False                                   # бонд ещё не прочитан — не судим
        with self.lock:
            st = self.s.setdefault("bond_short", {})
            if bonded < liab:
                if addr not in st:
                    st[addr] = {"liab": liab, "fee_gwei": max_fee_wei / 1e9, "t": time.time()}
                    self.tg(f"⚠️ Ставка ${profit_usd:,.0f} с {addr[:10]}: бонд {bonded:.4f} ETH < газа metacall "
                            f"≈{liab:.4f} ETH (maxFee {max_fee_wei / 1e9:.1f} gwei) — Atlas, вероятно, отбросит "
                            f"(InsufficientEscrow). Для maxFee до 25 gwei нужно ≈{LIAB_GAS * 25e9 * 1.1 / 1e18:.3f} ETH")
                short = True
            else:
                if st.pop(addr, None):
                    self.tg(f"✅ Бонд {addr[:10]} {bonded:.4f} ETH снова покрывает газ metacall "
                            f"(≈{liab:.4f} ETH при maxFee {max_fee_wei / 1e9:.1f} gwei)")
                short = False
        self.save()
        return short
