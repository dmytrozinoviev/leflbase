"""BR9a (2026-10-05) — реплей рынка Morpho Base через ТЕКУЩИЙ код: взяли бы мы чужие ликвидации (порт E2b v3).

Зачем. Живьём движок не выиграл ни одной гонки (BR0 F12); реплеи B4a/B4b (91/91, 14/14) доказывают прогноз
выстрела по времени, B5b/BR6 — calldata на двух призах. Вопрос «сколько из рынка месяца взял бы текущий код и
где теряет» без реплея всего рынка не отвечается. Вход — все `Liquidate` Morpho Blue в цепи, а не наши файры.

На каждое событие (блок N, победитель на idx i_w):
  1. liq(b) — `checkLiquidatable` БОЕВОГО v5 (тот же вердикт, что Morpho.liquidate, с начислением процентов) на
     состоянии конца b−1 в контексте блока b (blockOverrides: номер, время) = «первая tx блока b». Код v5 подставлен
     state override'ом — работает и на блоках до его деплоя 28.09 (owner и MORPHO у v5 — immutable в байткоде).
  2. K — начало непрерывного окна ликвидируемости, закончившегося у победителя (шаг назад ×2 до 1 ч + бинпоиск).
     liq(N) = нет → позиция стала ликвидируемой внутри блока победителя (Atlas: разлок в своей tx) → недостижимо.
  3. триггер в K: цена оракула рынка сменилась на старте K по времени (cutoff SVR) / tx в блоке K−1 / не цена.
  4. наш блок L: cutoff на Dual-фиде → выстрел по времени B4b, верх K; иначе реактивный путь (confirm на `latest`
     видит цену через ~0.3 с после запечатывания блока) → K+1 после cutoff, K после tx в K−1.
  5. на L: позиция, рынок, цена оракула, фиды Chainlink и 75 пулов v5 — на состоянии L−1 / контексте L →
     `MorphoAdapter.plan_liquidation` → `estimate_net_profit_usd` → `build_liquidation` (боевой код, флаги из .env),
     затем `eth_call` исполнения через зонд BR6 (оператор по override) → прирост owner'а = наша прибыль.
  6. вотчлист (приближение): ончейн-HF за 10 мин до K < MORPHO_WATCHLIST_HF_THRESHOLD.
  7. победитель: прибыль до газа (потоки loan/collateral на from/to tx), газ (L2 + L1), чаевые, idx.
Сбой RPC — третий исход (`rpc_fail`), не вердикт. Только чтение; БД, движок и .env не трогает.

Запуск (правило 12 — на сервере, текущий код — копией в ~/probes/br9_code, .env прода — только читается):
  BR9_DOTENV=/opt/le-base/.env PERIMETER_CBZEC=1 nohup bash ~/probes/bin/prod_probe_run.sh br9 \\
      ~/probes/br9_code/scripts/br9_market_replay.py ~/probes/br9_code/scripts/br9_report.py --days 30 &
Самопроверка (локально, минуты): --tx <хеш> … (события из квитанций).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.environ.get("BR9_DOTENV") or os.path.join(ROOT, ".env"))

import requests  # noqa: E402
from eth_abi import decode, encode  # noqa: E402
from eth_utils import keccak  # noqa: E402

import config  # noqa: E402

MORPHO = config.MORPHO_BLUE_ADDRESS
V5 = "0xABCDC1df8263e0F446a6132d03C3eA67445fEe81"
PROBE = "0x00000000000000000000000000000000B6B6B6B6"
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
LIQ_TOPIC = "0x" + keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
TRANSFER_TOPIC = "0x" + keccak(text="Transfer(address,address,uint256)").hex()
BLOCK_SEC = 2
WINDOW = 8_000
MP_T = "(address,address,address,address,uint256)"
SKIP_NAMES = {1: "healthy", 2: "no_debt", 3: "too_large", 4: "expired"}


def sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


ERRORS = {sel(s).hex(): s.split("(")[0] for s in (
    "NotOperator()", "BadCallback()", "BadHop()", "TargetNotAllowed()", "SwapFailed()",
    "ProfitTooLow(uint256,uint256)", "TokenCallFailed()", "Error(string)")}


class RpcFail(Exception):
    pass


class Rpc:
    """Архивные узлы с ротацией; три исхода: результат / revert (None) / RpcFail."""

    def __init__(self, urls: list):
        self.urls, self.i, self.n, self.fail = list(urls), 0, 0, 0

    def __call__(self, method: str, params: list, tries: int = 8):
        err = None
        for k in range(tries):
            url = self.urls[self.i % len(self.urls)]
            try:
                self.n += 1
                r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  timeout=40).json()
                if "result" in r:
                    return r["result"]
                e = r.get("error") or {}
                if "revert" in str(e).lower():
                    return None
                err = str(e)[:160] if e else str(r)[:160]      # 429 Infura: тело без result и error
            except Exception as ex:     # noqa: BLE001
                err = str(ex)[:160]
            self.i += 1
            time.sleep(min(8.0, 0.7 * (k + 1)))
        self.fail += 1
        raise RpcFail(f"{method}: {err}")

    def call(self, to: str, data: bytes, block: int, ctx: int | None = None, ts: int | None = None,
             state: dict | None = None, frm: str | None = None) -> bytes | None:
        """eth_call на состоянии конца `block`; ctx — номер/время блока исполнения (blockOverrides)."""
        tx = {"to": to, "data": "0x" + data.hex(), "gas": hex(30_000_000)}
        if frm:
            tx["from"] = frm
        params = [tx, hex(block), state or {}]
        if ctx is not None:
            params.append({"number": hex(ctx), "time": hex(ts)})
        r = self("eth_call", params)
        return None if r is None else bytes.fromhex(r[2:])


def node_check(urls: list, v5code: str, block: int) -> list:
    """Только узлы, которые честно исполняют state override И blockOverrides (иначе контекст блока молча
    неверный — вердикт был бы ложным)."""
    good = []
    for u in urls:
        host = u.split("/")[2]
        try:
            r = Rpc([u])
            want = 1_700_000_123
            ts = r.call(MC3, sel("getCurrentBlockTimestamp()"), block - 10, ctx=block + 5, ts=want)
            own = r.call(PROBE, sel("owner()"), block, state={PROBE: {"code": v5code}})
            ok = ts is not None and int.from_bytes(ts[:32], "big") == want and own is not None \
                and own[12:32].hex() != "00" * 20
            print(f"[BR9] node {host}: overrides {'OK' if ok else 'IGNORED → не используем'}", flush=True)
            if ok:
                good.append(u)
        except Exception as e:      # noqa: BLE001
            print(f"[BR9] node {host}: {str(e)[:100]} → не используем", flush=True)
    return good


def agg3(rpc: Rpc, calls: list, block: int, ctx: int | None = None, ts: int | None = None,
         state: dict | None = None) -> list:
    data = sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"], [calls])
    r = rpc.call(MC3, data, block, ctx, ts, state)
    if r is None:
        raise RpcFail("aggregate3 reverted")
    return decode(["(bool,bytes)[]"], r)[0]


class Replay:
    def __init__(self, rpc: Rpc, v5code: str, probe_code: str):
        self.rpc, self.v5code, self.probe_code = rpc, v5code, probe_code
        self.mkt: dict = {}
        self.dec: dict = {}
        self.feeds = dict(config.CHAINLINK_FEEDS)
        op_slot = keccak(encode(["address", "uint256"], [PROBE, 0])).hex()
        self.sim_state = {PROBE: {"code": probe_code},
                          V5: {"code": v5code, "stateDiff": {"0x" + op_slot: "0x" + "0" * 63 + "1"}}}
        self.view_state = {V5: {"code": v5code}}
        own = rpc.call(V5, sel("owner()"), int(rpc("eth_blockNumber", []), 16), state=self.view_state)
        self.owner = "0x" + own[12:32].hex()
        from core.adapters.morpho_adapter import MorphoAdapter
        config.MORPHO_V5_ENABLED = True
        config.MORPHO_V5_CONTRACT_ADDRESS = V5
        self.ad = MorphoAdapter(contract_address=V5)

    # ── цепь ─────────────────────────────────────────────────────────────────
    def market(self, mid: str) -> dict:
        if mid not in self.mkt:
            r = self.rpc.call(MORPHO, sel("idToMarketParams(bytes32)") + bytes.fromhex(mid[2:]), self.head)
            loan, coll, oracle, irm, lltv = decode(["address", "address", "address", "address", "uint256"], r)
            self.mkt[mid] = {"loan": loan, "coll": coll, "oracle": oracle, "irm": irm, "lltv": lltv}
        return self.mkt[mid]

    def decimals(self, tok: str) -> int:
        t = tok.lower()
        if t not in self.dec:
            r = self.rpc.call(tok, sel("decimals()"), self.head)
            self.dec[t] = int.from_bytes(r[:32], "big") if r else 18
        return self.dec[t]

    def liq(self, mp: tuple, borrower: str, b: int, ts_of, seized: int = 0, shares: int = 1) -> int:
        """Код вердикта v5 для первой tx блока b (0 = ликвидируема)."""
        data = sel(f"checkLiquidatable({MP_T},address,uint256,uint256)") + encode(
            [MP_T, "address", "uint256", "uint256"], [mp, borrower, seized, shares])
        r = self.rpc.call(V5, data, b - 1, b, ts_of(b), self.view_state)
        if r is None:
            raise RpcFail("checkLiquidatable reverted")
        return int.from_bytes(r[:32], "big")

    def price(self, oracle: str, state_b: int, ctx: int | None, ts_of) -> int | None:
        r = self.rpc.call(oracle, sel("price()"), state_b, ctx, ts_of(ctx) if ctx is not None else None)
        return int.from_bytes(r[:32], "big") if r else None

    def position(self, mid: str, borrower: str, b: int, ctx: int | None = None, ts: int | None = None):
        m = self.mkt[mid]
        calls = [(MORPHO, True, sel("position(bytes32,address)") + encode(["bytes32", "address"],
                                                                          [bytes.fromhex(mid[2:]), borrower])),
                 (MORPHO, True, sel("market(bytes32)") + bytes.fromhex(mid[2:])),
                 (m["oracle"], True, sel("price()"))]
        res = agg3(self.rpc, calls, b, ctx, ts)
        _ss, bshares, coll = decode(["uint256", "uint128", "uint128"], res[0][1])
        mk = decode(["uint128"] * 6, res[1][1])
        borrow = bshares * mk[2] // mk[3] if mk[3] else 0
        price = int.from_bytes(res[2][1][:32], "big") if res[2][0] else 0
        return coll, borrow, price

    def chainlink(self, b: int, ctx: int, ts: int) -> dict:
        syms = list(self.feeds)
        calls = [(self.feeds[s], True, sel("latestRoundData()")) for s in syms]
        out = {}
        for s, (ok, rd) in zip(syms, agg3(self.rpc, calls, b, ctx, ts)):
            if ok and len(rd) >= 64:
                ans = int.from_bytes(rd[32:64], "big", signed=True)
                if ans > 0:
                    out[s] = ans / config.chainlink_scale(s)
        return out

    def pools(self, b: int, coll_sym: str = "", loan_sym: str = "") -> int:
        from services import v5_pool_state as ps
        ps.clear()
        now = time.time()
        memo = getattr(self, "_pool_memo", None)
        if memo and memo[0] == b:                     # события одного блока (каскад) — одно чтение
            states, ticks = memo[1], memo[2]
        else:
            states, ticks = ps.parse_results(agg3(self.rpc, ps._calls(), b), now), {}
            self._pool_memo = (b, states, ticks)
        for pool, st in states.items():
            ps.set_state(pool, dict(st, ts=now))
        if ps.tick_mode() in ("shadow", "on"):        # BR9c: тики на том же блоке — только пулы маршрутов пары
            from core.adapters.morpho_v5_router import route_pools
            want = [p for p in route_pools(coll_sym, loan_sym) if p.lower() not in ticks]
            if want:
                ticks.update(ps.read_ticks(lambda c: agg3(self.rpc, c, b), states, now, want))
            for pool, tk in ticks.items():
                ps.set_ticks(pool, dict(tk, ts=now))
        return len(states)

    # ── одно событие ─────────────────────────────────────────────────────────
    def event(self, lg: dict, txinfo: dict, blk: dict, min_prem: float, max_back: int) -> dict:
        N = int(lg["blockNumber"], 16)
        mid = lg["topics"][1]
        borrower = "0x" + lg["topics"][3][26:]
        w = [int(lg["data"][2 + 64 * i: 2 + 64 * (i + 1)], 16) for i in range(5)]
        repaid, _rshares, seized, bad_debt = w[0], w[1], w[2], w[3]
        to = (txinfo.get("to") or "").lower()
        sel_in = (txinfo.get("input") or "")[:10].lower()
        seg = ("unknown" if not txinfo else "atlas" if (to in config.ATLAS_ENTRYPOINTS
                                                         or sel_in == config.ATLAS_METACALL_SELECTOR)
               else "ours" if to == V5.lower() else "open")
        tsN = int(blk["timestamp"], 16)

        def ts_of(b):
            return tsN - BLOCK_SEC * (N - b)

        m = self.market(mid)
        coll_sym = config._symbol_for_address(m["coll"])
        loan_sym = config._symbol_for_address(m["loan"])
        ev = {"k": "ev", "bn": N, "ts": tsN, "tx": lg["transactionHash"], "idx": int(lg["transactionIndex"], 16),
              "market": mid, "borrower": borrower, "pair": f"{coll_sym or m['coll'][:10]}/{loan_sym or m['loan'][:10]}",
              "seg": seg, "to": to, "from": (txinfo.get("from") or "").lower(),
              "tip_gwei": int(txinfo.get("maxPriorityFeePerGas") or txinfo.get("gasPrice") or "0x0", 16) / 1e9,
              "in_perimeter": m["coll"].lower() in {a.lower() for a in config.COLLATERAL_WHITELIST},
              "bad_debt": bad_debt > 0}
        lltv = m["lltv"] / 1e18
        lif = min(1.15, 1 / (0.3 * lltv + 0.7))
        ldec, cdec = self.decimals(m["loan"]), self.decimals(m["coll"])
        px = self.chainlink(N - 1, N, tsN)
        loan_usd = 1.0 if loan_sym in config.STABLECOINS else px.get(loan_sym or "", 0.0)
        coll_usd = px.get(coll_sym or "", 0.0)
        ev["debt_usd"] = repaid / 10 ** ldec * loan_usd if loan_usd else None
        ev["prem_usd"] = ev["debt_usd"] * (lif - 1) if ev["debt_usd"] is not None else None
        if not ev["in_perimeter"]:
            ev["cls"] = "outside"
            return ev
        if ev["prem_usd"] is None or ev["prem_usd"] < min_prem:
            ev["cls"] = "dust"
            return ev

        mp = (m["loan"], m["coll"], m["oracle"], m["irm"], m["lltv"])
        if self.liq(mp, borrower, N, ts_of) != 0:
            ev["K"], ev["window"] = N, 0
            ev["cls"] = "unreachable_atlas" if seg == "atlas" else "same_block"
            return ev
        # K: шаг назад ×2, затем бинпоиск (hi — ликвидируема, lo — нет)
        hi, d, lo = N, 1, None
        while d <= max_back:
            b = N - d
            if self.liq(mp, borrower, b, ts_of) != 0:
                lo = b
                break
            hi, d = b, d * 2
        if lo is None:
            ev["K"], ev["window"], ev["old"] = N - max_back, max_back, True
            K = None
        else:
            while hi - lo > 1:
                mid_b = (hi + lo) // 2
                if self.liq(mp, borrower, mid_b, ts_of) == 0:
                    hi = mid_b
                else:
                    lo = mid_b
            K = hi
            ev["K"], ev["window"] = K, N - K

        # триггер в K и наш блок L
        dual = set(getattr(config, "DUAL_AGGREGATOR_ASSETS", ()))
        svr = bool({coll_sym, loan_sym} & dual)
        if K is None:
            trig, L = "old", N
        else:
            p_start = self.price(m["oracle"], K - 1, K, ts_of)
            p_end_prev = self.price(m["oracle"], K - 1, None, ts_of)
            p_start_prev = self.price(m["oracle"], K - 2, K - 1, ts_of)
            trig = ("cutoff" if p_start != p_end_prev else "tx" if p_end_prev != p_start_prev else "nonprice")
            ev["price_move_bp"] = ((p_start / p_start_prev - 1) * 1e4) if p_start and p_start_prev else None
            if trig == "cutoff" and svr:
                L, ev["path"] = K, "shot"            # B4b: подпись до N*, отправка ts(N*)−2.3 с → верх N*
            elif trig == "cutoff":
                L, ev["path"] = K + 1, "reactive"
            else:
                L, ev["path"] = K, "reactive"
        ev["trigger"], ev["svr"], ev["L"] = trig, svr, L
        ev["race"] = ("ahead" if L < N else "same_block" if L == N else "late")
        sim_at = min(L, N)
        ev["sim_at"] = sim_at

        # вотчлист: ончейн-HF за 10 мин до K
        kw = (K or N - max_back) - 300
        try:
            c_w, b_w, p_w = self.position(mid, borrower, kw)
            ev["hf_t10"] = (c_w * p_w / 1e36 * lltv / b_w) if b_w else None
        except RpcFail:
            ev["hf_t10"] = None

        # план и calldata боевым кодом на состоянии sim_at−1 / контексте sim_at
        coll_raw, borrow_raw, oracle_price = self.position(mid, borrower, sim_at - 1, sim_at, ts_of(sim_at))
        pxs = self.chainlink(sim_at - 1, sim_at, ts_of(sim_at))
        from cache.gas_cache import update_gas_price
        from cache.price_cache import update_price
        for s, p in pxs.items():
            update_price(s, p)
        update_gas_price(max(0.001, int(blk.get("baseFeePerGas", "0x0"), 16) / 1e9))
        ev["pools_fresh"] = self.pools(sim_at - 1, coll_sym, loan_sym)
        debt_usd_engine = borrow_raw / 10 ** ldec * loan_usd
        if debt_usd_engine < config.MORPHO_MIN_DEBT_USD:
            ev["cls"] = "engine_reject"
            ev["why"] = "below_min_debt"
            return ev
        record = {"market_params": {"loanToken": m["loan"], "collateralToken": m["coll"], "oracle": m["oracle"],
                                    "irm": m["irm"], "lltv_wad": m["lltv"]},
                  "collateral_symbol": coll_sym, "debt_symbol": loan_sym, "loan_decimals": ldec,
                  "oracle_price": oracle_price, "collateral_raw": coll_raw, "borrow_raw": borrow_raw}
        try:
            plan = self.ad.plan_liquidation(record)
            est = self.ad.estimate_net_profit_usd(record, plan)
            cd = self.ad.build_liquidation(record, borrower, None, plan)
        except Exception as e:      # noqa: BLE001
            ev["cls"], ev["why"] = "engine_reject", f"plan: {str(e)[:120]}"
            return ev
        ev["est_usd"], ev["plan_seized"], ev["plan_gas"] = est, plan["seized"], plan["gas_estimate"]
        ev["partial"] = bool(plan.get("depth_capped"))
        ev["eth_usd"] = pxs.get("WETH")
        if plan.get("leg_gas"):                       # BR14b: план по ставке гонки
            ev["leg_gas"] = plan["leg_gas"]
        ev["legs"] = len(plan.get("legs") or [])
        ev["tick_mode"] = ps_mode = __import__("services.v5_pool_state", fromlist=["x"]).tick_mode()
        if ps_mode != "off":                          # BR9c: ноги плана обеими моделями
            ev["plan_legs"] = [{"amount": lg["amount"], "hops": [list(h) for h in lg["hops"]]} for lg in plan["legs"]]
            ev["plan_repaid"], ev["plan_out"] = plan["repaid"], plan["expected_out_raw"]
            from core.adapters.morpho_v5_router import reprice_legs
            from services import v5_pool_state as ps
            ev["out_cp_vs_repaid"] = (reprice_legs(plan["legs"], ps.get_state, time.time()) or 0) / plan["repaid"]
            ev["out_tick_vs_repaid"] = ((reprice_legs(plan["legs"], ps.get_state, time.time(), ps.get_ticks) or 0)
                                        / plan["repaid"])
        if est < config.MORPHO_MIN_PROFIT_USD:
            ev["cls"], ev["why"] = "engine_reject", f"low_profit est ${est:.2f}"
            return ev

        # исполнение: зонд → v5.liquidate, первая tx блока sim_at
        data = sel("run(address,bytes,address,address,address)") + encode(
            ["address", "bytes", "address", "address", "address"], [V5, cd, m["loan"], m["coll"], self.owner])
        r = self.rpc.call(PROBE, data, sim_at - 1, sim_at, ts_of(sim_at), self.sim_state,
                          frm="0x000000000000000000000000000000000000dEaD")
        if r is None:
            raise RpcFail("probe reverted")
        ok, d_loan, d_coll, gas, ret = decode(["bool", "uint256", "uint256", "uint256", "bytes"], r)
        ev["sim_gas"] = gas
        ev["sim_usd"] = d_loan / 10 ** ldec * loan_usd + d_coll / 10 ** cdec * coll_usd
        if not ok:
            ev["cls"] = "sim_revert"
            ev["why"] = ERRORS.get(ret[:4].hex(), "0x" + ret[:4].hex() if ret else "empty")
            if ev["why"] == "ProfitTooLow" and len(ret) >= 68:
                got, need = decode(["uint256", "uint256"], ret[4:68])
                ev["got_vs_need"] = got / need if need else None      # выход свопа / (repaid + minProfit)
                ev["plan_out_vs_need"] = plan["expected_out_raw"] / need if need else None
        elif d_loan == 0 and d_coll == 0:
            code = self.liq(mp, borrower, sim_at, ts_of, seized=plan["seized"], shares=0)
            ev["cls"], ev["why"] = "sim_skip", SKIP_NAMES.get(code, str(code))
        else:
            ev["cls"] = {"ahead": "would_take", "same_block": "race_same_block", "late": "lost_late"}[ev["race"]]
        return ev

    def winner(self, ev: dict, receipt: dict, m: dict, coll_usd: float, loan_usd: float, eth_usd: float) -> None:
        """Прибыль победителя до газа: loan/collateral, пришедшие на from/to его tx, минус ушедшие КОНТРАГЕНТАМ
        (тем, кто в этой же tx что-то прислал: Morpho, пулы, флеш-кредиторы). Вывод на прочие адреса — его
        кошелёк прибыли (28.09 cbZEC: 2 534.63 USDC ушли на 0xfae9…), это удержанная прибыль, не расход."""
        me = {ev["from"], ev["to"]}
        net = {m["loan"].lower(): 0, m["coll"].lower(): 0}
        moves = []
        for lg in receipt.get("logs", []):
            if not lg["topics"] or lg["topics"][0] != TRANSFER_TOPIC or len(lg["topics"]) < 3:
                continue
            v = int(lg["data"], 16) if lg["data"] not in ("0x", "") else 0
            moves.append((lg["address"].lower(), "0x" + lg["topics"][1][26:], "0x" + lg["topics"][2][26:], v))
        # контрагент — прислал ЛЮБОЙ токен (пул промежуточного хопа cbXRP→WETH отдаёт WETH, не USDC)
        peers = {src for _a, src, dst, _v in moves if dst in me and src not in me}
        for a, src, dst, v in moves:
            if a not in net:
                continue
            if dst in me and src not in me:
                net[a] += v
            if src in me and dst in peers:
                net[a] -= v
        ev["win_usd"] = (net[m["loan"].lower()] / 10 ** self.decimals(m["loan"]) * loan_usd
                         + net[m["coll"].lower()] / 10 ** self.decimals(m["coll"]) * coll_usd)
        gas_eth = (int(receipt.get("gasUsed", "0x0"), 16) * int(receipt.get("effectiveGasPrice", "0x0"), 16)
                   + int(receipt.get("l1Fee", "0x0") or "0x0", 16)) / 1e18
        ev["win_gas_usd"] = gas_eth * eth_usd
        ev["win_gas"] = int(receipt.get("gasUsed", "0x0"), 16)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=30.0)
    ap.add_argument("--from-block", type=int)
    ap.add_argument("--to-block", type=int)
    ap.add_argument("--tx", nargs="*", help="самопроверка: только события этих tx")
    ap.add_argument("--borrower")
    ap.add_argument("--min-prem", type=float, default=1.0)
    ap.add_argument("--max-back", type=int, default=1800, help="блоков назад при поиске K (1800 = 1 ч)")
    a = ap.parse_args()

    env_urls = os.environ.get("BR9_RPC")
    urls = ([u.strip() for u in env_urls.split(",") if u.strip()] if env_urls else
            [u for u in (getattr(config, n, "") for n in ("RPC_INFURA", "RPC_DRPC_KEY", "RPC_BLASTAPI",
                                                            "RPC_TENDERLY")) if u])
    rpc0 = Rpc(urls)
    head = int(rpc0("eth_blockNumber", []), 16)
    v5code = rpc0("eth_getCode", [V5, "latest"])
    good = node_check(urls, v5code, head - 1_000_000)
    if not good:
        sys.exit("нет узлов, честно исполняющих state/block overrides")
    rpc = Rpc(good)
    probe_code = open(os.path.join(ROOT, "scripts", "br6", "BR6Probe.runtime.hex")).read().strip()
    rp = Replay(rpc, v5code, probe_code)
    rp.head = head

    t0 = time.time()
    if a.tx:
        logs = []
        for h in a.tx:
            rc = rpc("eth_getTransactionReceipt", [h])
            logs += [dict(lg, transactionIndex=rc["transactionIndex"]) for lg in rc["logs"]
                     if lg["address"].lower() == MORPHO.lower() and lg["topics"][0] == LIQ_TOPIC]
    else:
        start = a.from_block or head - int(a.days * 86400 / BLOCK_SEC)
        end = a.to_block or head
        topics = [LIQ_TOPIC, None, None, ("0x" + "0" * 24 + a.borrower[2:].lower()) if a.borrower else None]
        def get_logs(b: int, e: int) -> list:
            """Окно getLogs; отказ — пополам (как скан BR5)."""
            try:
                return rpc("eth_getLogs", [{"address": MORPHO, "fromBlock": hex(b), "toBlock": hex(e),
                                            "topics": topics}])
            except RpcFail:
                if e - b < 250:
                    raise
                m = (b + e) // 2
                return get_logs(b, m) + get_logs(m + 1, e)

        logs, b = [], start
        while b <= end:
            e = min(b + WINDOW - 1, end)
            logs += get_logs(b, e)
            b = e + 1
    print(f"[BR9] событий Liquidate: {len(logs)}, узлы {[u.split('/')[2] for u in good]}", flush=True)

    out = open(a.out, "w")
    n_cls: dict = {}
    for i, lg in enumerate(logs):
        N = int(lg["blockNumber"], 16)
        ev = {"k": "ev", "bn": N, "tx": lg["transactionHash"]}
        try:
            txinfo = rpc("eth_getTransactionByHash", [lg["transactionHash"]]) or {}
            blk = rpc("eth_getBlockByNumber", [hex(N), False])
            ev = rp.event(lg, txinfo, blk, a.min_prem, a.max_back)
            if ev.get("cls") not in ("outside", "dust") and ev["seg"] != "atlas":
                m = rp.mkt[ev["market"]]
                px = rp.chainlink(N - 1, N, int(blk["timestamp"], 16))
                cs, ls = config._symbol_for_address(m["coll"]), config._symbol_for_address(m["loan"])
                rc = rpc("eth_getTransactionReceipt", [lg["transactionHash"]])
                rp.winner(ev, rc, m, px.get(cs or "", 0.0),
                          1.0 if ls in config.STABLECOINS else px.get(ls or "", 0.0), px.get("WETH", 0.0))
        except RpcFail as e:
            ev.update({"cls": "rpc_fail", "why": str(e)[:160]})
        except Exception as e:      # noqa: BLE001
            ev.update({"cls": "error", "why": f"{type(e).__name__}: {str(e)[:160]}"})
        n_cls[ev.get("cls")] = n_cls.get(ev.get("cls"), 0) + 1
        out.write(json.dumps(ev, default=str) + "\n")
        out.flush()
        if (i + 1) % 25 == 0 or a.tx:
            print(f"[BR9] {i + 1}/{len(logs)} rpc={rpc.n} fail={rpc.fail} {n_cls} "
                  f"({time.time() - t0:.0f} s)", flush=True)
    out.write(json.dumps({"k": "meta", "head": head, "days": a.days, "events": len(logs), "rpc": rpc.n,
                          "rpc_failed": rpc.fail, "nodes": [u.split("/")[2] for u in good],
                          "min_profit_usd": config.MORPHO_MIN_PROFIT_USD, "min_debt_usd": config.MORPHO_MIN_DEBT_USD,
                          "watch_hf": config.MORPHO_WATCHLIST_HF_THRESHOLD,
                          "perimeter_cbzec": bool(getattr(config, "PERIMETER_CBZEC", False)),
                          "sec": round(time.time() - t0), "ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())})
              + "\n")
    out.close()
    print(f"[BR9] готово: {n_cls}, rpc={rpc.n}, {time.time() - t0:.0f} s", flush=True)


if __name__ == "__main__":
    main()
