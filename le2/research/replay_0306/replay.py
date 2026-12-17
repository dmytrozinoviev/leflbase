"""Реплей пролива 03–06.12 для сессии 5: M1 «Morpho за разлоком» (`strategies/morpho_unlock.py`) против победителей
Morpho вне Atlas — встали бы мы раньше, сколько дал бы наш маршрут на Lite V3, перебивает ли наш tip победителя.

Запуск — только на сервере после сбора сессии 2 (`run.sh`: anvil + бесключевой архив малыми дозами). На цепь ничего:
всё исполняется в anvil.
  python -m research.replay_0306.replay --data <data/ сбора> --fork http://127.0.0.1:8548 --up <архив> [--n 30]

По каждому победителю (одна ликвидация Morpho в tx, не Atlas; порядок inputs.json — cbBTC по марже первыми):
  1. Раунд — по `oracle.jsonl`: последний разлок Dual фида залога рынка не позже (bw, iw) — блок b0 и idx metacall,
     его transmit (AnswerUpdated R) — блок bt и ответ. Разлока за 150 блоков нет → cutoff (M3, не здесь).
  2. План — anvil у bt + REACT − 1 (там его построил бы бой; позже — взгляд в будущее): книга Morpho (рынок, заёмщики его ликвидаций в b0..b0+150), фиды, пулы `pools.json` с форка
     → `MorphoUnlock.on_transmit` тем же кодом, что пойдёт в бой. Lite V3 — развёрнут на форке со своего адреса.
  3. Когда tx в пуле: transmit + REACT блоков (видим голову на N+2, плюс подпись). Раньше — точки не считаются.
  4. Точки (первая истинная — наша посадка; `block ≤ ub` не проверяем — перекат):
       b0·mc   — в b0 сразу за metacall (anvil: повтор блока до metacall включительно);
       end·b   — конец блока b ∈ [b0, bw−1] = начало b+1 (хранилище архива на блоке b, без anvil);
       bw·pre  — в bw перед победителем (anvil: повтор блока до iw−1) — здесь вперёд только при нашем tip ≥ его.
     В первой истинной — наша tx на anvil (состояние точки) → прибыль Lite V3, газ, чистые по base fee блока посадки.
     «Условия истинны, а минус» — главный счётчик (ворота обязаны его держать нулём, v1 2459: 0 из 24).
Итог — `result.json` и сводка по классам (b0 / tail / dust по bw − b0).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from eth_abi import decode as abi_decode, encode as abi_encode
from eth_utils import keccak

from chain.rpc import Pool
from dex.gates import GateParams
from dex.pools import Pools
from dex.router import Params as RouterParams
from chain.gas import max_tip_wei
from exec.bid import classes
from oracle.aggregators import T_ANSWER_UPDATED, T_SECONDARY, Feeds, Round
from ops import config
from protocols.morpho.book import MorphoBook
from research.fork_2459 import gates_fork
from research.fork_2459.gates_fork import Fork, PatientPool, T_LIQ as T_BATCH, pred_ok, sel, slow_fork_reads
from strategies.morpho_unlock import Env, M1Params, MorphoUnlock

ROOT = Path(__file__).resolve().parents[2]
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
T_MORPHO_LIQ = "0x" + keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
WETH = "0x4200000000000000000000000000000000000006"
LANE = "0x0000000000000000000000000000000000e20306"     # свой адрес на форке (не EOA флота и не v1)
GW = 10 ** 9
REACT = 3                     # tx в пуле через N блоков после transmit: голова на N+2 (Denim) + подпись
DUST = 150
SEL_SLOT0 = sel("slot0()")


def _int24(w: bytes) -> int:
    """int24 из слова ABI (знаковое расширение на 32 байта)."""
    return int.from_bytes(w, "big", signed=True)


def words(data: str) -> list[int]:
    d = data[2:]
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def load_data(d: Path) -> tuple[dict, list, dict]:
    """receipts.jsonl → {hash: квитанция}; oracle.jsonl → логи [агрегатор, топики, data, блок, idx, tx]; inputs.json."""
    rc = {}
    for line in open(d / "receipts.jsonl"):
        try:
            h, v = json.loads(line)
            rc[h] = v
        except (ValueError, TypeError):
            continue                                  # оборванная строка сбора
    logs = []
    for line in open(d / "oracle.jsonl"):
        try:
            logs += json.loads(line)[2]
        except (ValueError, TypeError, IndexError):
            continue
    logs.sort(key=lambda x: (x[3], x[4]))
    return rc, logs, json.load(open(d / "inputs.json"))


def winners(rc: dict, inp: dict, n: int) -> list[dict]:
    """Победители Morpho вне Atlas с одной ликвидацией в tx, в порядке inputs.json (приоритет 1)."""
    out = []
    for h, p in inp["txs"]:
        v = rc.get(h)
        if p != 1 or not v or v.get("status") != 1 or v.get("to") == ATLAS:
            continue
        liq = [lg for lg in v["logs"] if lg[1] and lg[1][0] == T_MORPHO_LIQ]
        if len(liq) != 1:
            continue
        _a, t, data = liq[0]
        w = words(data)
        out.append({"tx": h, "bw": v["blk"], "iw": v["idx"], "egp": v["egp"], "gas": v["gas"], "id": t[1].lower(),
                    "borrower": "0x" + t[3][-40:].lower(), "repaid": w[0], "seized": w[2]})
        if len(out) >= n:
            break
    return out


def market_liqs(rc: dict) -> dict[str, list[tuple[int, str]]]:
    """Рынок → [(блок, заёмщик)] всех ликвидаций сбора (Atlas и вне) — цели раунда для книги реплея."""
    out: dict[str, list] = {}
    for v in rc.values():
        for _a, t, _d in v.get("logs", []):
            if t and t[0] == T_MORPHO_LIQ and len(t) >= 4:
                out.setdefault(t[1].lower(), []).append((v["blk"], "0x" + t[3][-40:].lower()))
    return out


def round_of(logs: list, aggs: set[str], bw: int, iw: int) -> dict | None:
    """Последний разлок агрегаторов `aggs` не позже (bw, iw) в пределах DUST и transmit его раунда."""
    un = None
    for a, t, _d, b, i, tx in logs:
        if (b, i) > (bw, iw):
            break
        if a in aggs and t[0] == T_SECONDARY and bw - b <= DUST:
            un = {"agg": a, "round": int(t[1] if len(t) > 1 else _d, 16) & 0xFFFFFFFF, "b0": b, "i0": i, "mc": tx}
    if un is None:
        return None
    for a, t, d, b, i, tx in logs:
        if a == un["agg"] and t[0] == T_ANSWER_UPDATED and len(t) >= 3 and int(t[2], 16) == un["round"]:
            ans = int(t[1], 16)
            un.update(bt=b, it=i, answer=ans - (1 << 256) if ans >= 1 << 255 else ans, tt=tx)
            return un
    return None


class Replay:
    def __init__(self, a: argparse.Namespace):
        self.a, self.cfg = a, config.load()
        slow_fork_reads()
        self.f = Fork(a.fork)
        self.up = PatientPool([u for u in a.reads.split(",") if u] or [a.up], "up", timeout=120, spread=True)
        # чтения книги/фидов/пулов — на блоке, где форк ещё не тронут: то же состояние берём из архива напрямую (16.12:
        # через холодный anvil план читал ≈14k вызовов ≈45 мин на победителя); anvil — только для наших tx и повтора блока
        self.read = self.up
        gates_fork.SLOW_BATCH = 100
        self.errs = {e["name"]: "0x" + keccak(text=e["name"] + "(" + ",".join(i["type"] for i in e["inputs"]) + ")").hex()[:8]
                     for e in json.loads((ROOT / "contracts/out/MorphoLiteLiquidatorV3.sol/MorphoLiteLiquidatorV3.json")
                                         .read_text())["abi"] if e["type"] == "error"}
        self.morpho, self.mc = self.cfg.morpho.address.lower(), self.cfg.chain.multicall3
        self.table = json.loads((ROOT / "networks" / self.cfg.chain.name / "pools.json").read_text())
        self.art = json.loads((ROOT / "contracts/out/MorphoLiteLiquidatorV3.sol/MorphoLiteLiquidatorV3.json").read_text())

    async def reset(self, block: int) -> None:
        await self.f("anvil_reset", [{"forking": {"jsonRpcUrl": self.a.up, "blockNumber": block}}])

    async def deploy(self, loan: str) -> str:
        await self.f("anvil_impersonateAccount", [LANE])
        await self.f("anvil_setBalance", [LANE, hex(10 ** 19)])
        rc = await self.f.send({"from": LANE, "gas": hex(8_000_000), "data": self.art["bytecode"]["object"]
                                + abi_encode(["address"], [self.morpho]).hex()})
        lite = rc["contractAddress"]
        await self.f.send({"from": LANE, "to": lite, "gas": hex(200_000), "data": "0x" + (
            sel("approveMorpho(address,bool)") + abi_encode(["address", "bool"], [loan, True])).hex()})
        return lite.lower()

    async def redeploy(self, loan: str, want: str) -> None:
        """После сброса форка Lite V3 разворачивается заново: тот же адрес (LANE, nonce 0), иначе calldata плана мимо."""
        got = await self.deploy(loan)
        if got != want:
            raise RuntimeError(f"Lite V3 на форке {got} ≠ адрес плана {want}")

    async def replay_block(self, block: int, upto_idx: int) -> None:
        """Повтор tx блока с idx ≤ upto_idx на anvil, стоящем у block−1 (депозиты L1 не повторяются)."""
        blk = (await self.up.get_block(block, full=True)).value
        ts = int(blk["timestamp"], 16)
        for t in blk["transactions"]:
            idx = int(t["transactionIndex"], 16)
            if idx > upto_idx:
                break
            if t.get("type") == "0x7e":
                continue
            await self.f.send_as(t, ts)                    # сырые tx старых блоков бесключевые архивы не отдают

    async def base_ts(self, block: int) -> tuple[int, int]:
        b = (await self.up.get_block(block)).value
        return int(b.get("baseFeePerGas") or "0x0", 16), int(b["timestamp"], 16)

    async def preds_up(self, preds: list[dict], block: int) -> bool:
        """Условия по хранилищу архива на конце блока (без anvil)."""
        for pr in preds:
            q = pr["params"]
            r = await self.up.call("eth_getStorageAt", [q["address"], q["slot"], hex(block)])
            if not r.ok:
                raise RuntimeError(f"storage {q['address']}@{block}: {r.error}")
            v = int(r.value, 16) & (int(q["mask"], 16) if "mask" in q else (1 << 256) - 1)
            x = int(q["value"], 16)
            if not {">=": v >= x, "<=": v <= x, ">": v > x, "<": v < x, "=": v == x, "!=": v != x}[q["op"]]:
                return False
        return True

    async def plan(self, w: dict, rd: dict, borrowers: set[str]) -> tuple[object, MorphoUnlock, float] | None:
        """План M1 для раунда на состоянии блока, где его построил бы бой: transmit + REACT − 1 (ревью 15.12: на b0−1 —
        взгляд в будущее на b0 − bt блоков). (план цели победителя, стратегия, wei за единицу займа)."""
        blk = rd["bt"] + REACT - 1
        await self.reset(blk)
        book = MorphoBook(self.read, self.mc, self.morpho)
        book.add((w["id"], b) for b in borrowers | {w["borrower"]})
        if await book.load_markets(blk) != 1:
            return None
        await book.refresh(book.verify_batch(0), blk)
        await book.tick(blk)
        m = book.markets[w["id"]]
        feeds = Feeds(self.read, self.mc)
        feeds.want(book.feed_proxies())
        await feeds.resolve(blk)
        pools = Pools(self.read, self.mc, self.table, window_ticks=self.cfg.dex.window_ticks)
        await pools.load_static(blk)
        toks = {m.coll, m.loan, WETH, *self.cfg.dex.mids}
        only = [p.addr for p in pools.pools.values() if p.t0 in toks and p.t1 in toks]
        await pools.refresh(blk, only)
        await pools.refresh_ticks(blk, only)
        now = time.time()
        for p in pools.pools.values():
            p.ts = p.ticks_ts = now if p.ticks is not None else 0.0

        def wei_per(tok: str) -> float | None:
            if tok == WETH:
                return 1.0
            ps = [p for p in pools.for_pair(tok, WETH) if p.sqrt_p and p.liq]
            if not ps:
                return None
            p = max(ps, key=lambda x: x.liq)
            px = (p.sqrt_p / 2 ** 96) ** 2               # token1 за token0 в сырых единицах
            return 1.0 / px if p.t0 == WETH else px
        lite = await self.deploy(m.loan)
        cfg = self.cfg
        s = MorphoUnlock(book, feeds, pools, lite=lite, p=M1Params(**cfg.m1.model_dump()),
                         gate=GateParams(**cfg.gate.model_dump()), router=RouterParams(mids=tuple(cfg.dex.mids)),
                         classes=classes(cfg.bid), wei_per=wei_per)
        base, ts = await self.base_ts(blk + 1)
        env = Env(head=blk, ts=ts, base_wei=base, tip_floor_wei=int(cfg.vt.tip_floor_gwei * GW),
                  balance_wei=int(self.a.balance_eth * 1e18), l1_fee_wei=0, free=max(4, len(borrowers) + 1),
                  bump=cfg.vt.replace_bump, mult=cfg.vt.basefee_mult, reserve_pct=cfg.vt.reserve_pct)
        r = Round(rd["agg"], rd["round"], rd["answer"], 0, rd["bt"], rd["tt"], rd["it"])
        plans = s.on_transmit(r, env)
        mine = next((p for p in plans if p.meta["borrower"] == w["borrower"]), None)
        return (mine, s, wei_per(m.loan)) if mine else (None, s, 0.0)

    async def hop_gas_pre(self, p) -> dict[str, dict]:
        """G18: тик каждого пула ног до нашей tx (slot0 — слово 1 у UniV3/Pancake/SlipStream)."""
        out: dict[str, dict] = {}
        for a in p.meta.get("pools", []):
            try:
                r = await self.f("eth_call", [{"to": a, "data": "0x" + SEL_SLOT0.hex()}, "latest"])
                out[a] = {"t0": _int24(bytes.fromhex(r[2:])[32:64])}
            except Exception:                         # замер газа не должен ронять строку реплея (ревью 16.12)
                out[a] = {"t0": None}
        return out

    async def hop_gas_post(self, rc: dict, hops: dict[str, dict], pools) -> list[dict]:
        """G18: газ вызова каждого пула по трассе (кадр вызова пула целиком, с колбэком) и пересечённые
        инициализированные тики (тик до → тик Swap-события; тики пула — из чтения плана)."""
        try:
            tr = await self.f("debug_traceTransaction", [rc["transactionHash"], {"tracer": "callTracer"}])
        except RuntimeError as e:
            return [{"err": str(e)[:80]}]
        gas: dict[str, int] = {}
        stack = [tr]
        while stack:
            node = stack.pop()
            to = (node.get("to") or "").lower()
            if to in hops:
                gas[to] = gas.get(to, 0) + int(node.get("gasUsed", "0x0"), 16)
                continue                              # вложенные кадры (колбэк, gauge) — внутри газа пула
            stack.extend(node.get("calls") or [])
        t1: dict[str, int] = {}
        for lg in rc["logs"]:
            a, data = lg["address"].lower(), bytes.fromhex(lg["data"][2:])
            if a in hops and len(data) >= 160:        # Swap: amount0, amount1, √P, L, tick (+ у Pancake комиссии)
                t1[a] = _int24(data[128:160])
        out = []
        for a, h in hops.items():
            st = pools.pools.get(a)
            tk, lo, hi = (st.ticks or []) if st else [], h.get("t0"), t1.get(a)
            n = sum(1 for t in tk if min(lo, hi) < t <= max(lo, hi)) if lo is not None and hi is not None else None
            out.append({"pool": a, "venue": st.venue if st else "?", "gas": gas.get(a), "ticks": n})
        return out

    async def execute(self, p, base: int, wpl: float, ts: int, pools=None) -> dict:
        """Наша tx на текущем состоянии anvil: прибыль Lite V3 (в займе) → ETH, газ по историческому base fee."""
        await self.f("anvil_impersonateAccount", [LANE])
        await self.f("anvil_setNextBlockBaseFeePerGas", [hex(base)])   # исторический base fee блока посадки
        sn = await self.f("evm_snapshot", [])
        stamped = None                             # время блока посадки (16.12: без него — часы сервера → gauge Slipstream «GL»)
        for t in (ts, ts + 1, ts + 2):             # anvil не берёт время ≤ последнего блока (b0 уже повторён с ts)
            try:
                await self.f("evm_setNextBlockTimestamp", [t])
                stamped = t
                break
            except RuntimeError:
                continue
        tx = {"from": LANE, "to": p.to, "data": "0x" + p.data.hex(), "gas": hex(int(p.gas_limit * self.a.gas_mult)),
              "maxPriorityFeePerGas": hex(p.tip_wei), "maxFeePerGas": hex(p.tip_wei + 4 * base + GW)}
        hops = await self.hop_gas_pre(p) if pools is not None else {}
        hop_rows = None
        try:
            rc = await self.f.send(tx)
            if hops and rc["status"] == "0x1":       # трасса — до отката снимка (после него tx на форке нет)
                hop_rows = await self.hop_gas_post(rc, hops, pools)
        finally:
            await self.f("evm_revert", [sn])
        why = None
        if rc["status"] == "0x0":                  # причина отката: тот же вызов на том же состоянии (снимок откачен)
            try:
                await self.f("eth_call", [{k: tx[k] for k in ("from", "to", "data", "gas")}, "latest"])
                why = "eth_call прошёл (откат только в блоке: газ/окружение)"
            except RuntimeError as e:
                s = str(e)
                why = next((f"{n} {sel_}" for n, sel_ in self.errs.items() if sel_ in s), s[:160])
            try:                                   # кто внутри откатился: самый глубокий кадр с ошибкой (callTracer anvil)
                tr = await self.f("debug_traceCall", [{k: tx[k] for k in ("from", "to", "data", "gas")}, "latest",
                                                      {"tracer": "callTracer"}])
                path, node = [], tr
                while node:
                    path.append(f"{node.get('type', '')} {node.get('to', '')[:10]} {(node.get('input') or '')[:10]}")
                    bad = [c for c in node.get("calls") or [] if c.get("error")]
                    if not bad:
                        break
                    node = bad[-1]
                why = f"{why} | {node.get('error')} {node.get('revertReason') or ''} @ {node.get('to')} " \
                      f"sel {(node.get('input') or '')[:10]} | путь: " + " → ".join(path)
            except RuntimeError as e:
                why = f"{why} | трасса: {str(e)[:80]}"
        gas, prof, took = int(rc["gasUsed"], 16), 0, False
        for lg in rc["logs"]:
            if lg["address"].lower() == p.to and lg["topics"][0] == T_BATCH:
                wds = abi_decode(["uint256"] * 5, bytes.fromhex(lg["data"][2:]))
                took, prof = wds[1] > 0, wds[4]
        gas_eth = gas * (base + p.tip_wei) / 1e18
        prof_eth = prof * wpl / 1e18
        # ревью 16.12: стенд шлёт лимит × gas_mult с баланса LANE 10 ETH. Пишем, прошла бы tx в боевой конфигурации:
        # limit_ok — тот же вызов с лимитом плана на том же снимке не откатывается (газ ≤ лимита не доказывает: gauge
        # Slipstream проверяет gasleft, G18); balance_ok — ставка влезает в баланс полосы по формуле ядра (×bump, резерв)
        limit_ok = None
        if took and self.a.gas_mult != 1.0:
            try:
                await self.f("eth_call", [{k: tx[k] for k in ("from", "to", "data")} | {"gas": hex(p.gas_limit)}, "latest"])
                limit_ok = True
            except RuntimeError:
                limit_ok = False
        elif took:
            limit_ok = True
        vt = self.cfg.vt
        room = max_tip_wei(int(self.a.balance_eth * 1e18), int(p.gas_limit * self.a.gas_mult), base, vt.basefee_mult, 0,
                           vt.reserve_pct, vt.replace_bump)
        return {"what": "взяли" if took else ("ОТКАТ" if rc["status"] == "0x0" else "пусто"), "why": why,
                "balance_ok": p.tip_wei <= room, "limit_ok": limit_ok,
                "ts_off": None if stamped is None else stamped - ts, "gas": gas, "hops": hop_rows,
                "profit_eth": round(prof_eth, 6), "gas_eth": round(gas_eth, 6), "net_eth": round(prof_eth - gas_eth, 6)}

    async def one(self, w: dict, logs: list, mliq: dict) -> dict:
        row = {k: w[k] for k in ("tx", "bw", "iw", "borrower")} | {"market": w["id"][:18]}
        await self.reset(w["bw"] - 1)
        book = MorphoBook(self.read, self.mc, self.morpho)
        book.add([(w["id"], w["borrower"])])
        if await book.load_markets(w["bw"] - 1) != 1:
            return row | {"skip": "рынок не прочитан"}
        m = book.markets[w["id"]]
        feeds = Feeds(self.read, self.mc)
        feeds.want([px for px, e in m.feeds if e > 0])            # фиды залога
        await feeds.resolve(w["bw"] - 1)
        aggs = {f.agg for f in feeds.by_proxy.values() if f.kind == "dual" and f.agg}
        if not aggs:
            return row | {"skip": "у залога нет Dual (M4)"}
        rd = round_of(logs, aggs, w["bw"], w["iw"])
        if rd is None:
            return row | {"skip": "cutoff или нет transmit в логах (M3)"}
        d = w["bw"] - rd["b0"]
        base_w, ts_w = await self.base_ts(w["bw"])
        row |= {"pair": f"{m.coll_sym}/{m.loan_sym}", "b0": rd["b0"], "d": d, "lead": rd["b0"] - rd["bt"],
                "klass_w": "b0" if d == 0 else "tail" if d <= 10 else "dust", "tip_w_gwei": round((w["egp"] - base_w) / GW, 3)}
        borrowers = {b for blk, b in mliq.get(w["id"], []) if rd["b0"] <= blk <= rd["b0"] + DUST}
        got = await self.plan(w, rd, borrowers)
        if got is None or got[0] is None:
            return row | {"skip": "M1 не поставил план", "why": got[1].why if got else {}}
        p, _s, wpl = got
        row |= {k: p.meta[k] for k in ("klass", "tip_gwei", "x", "a_move", "part", "gas_exp")} | {
            "edge_eth": round(p.meta["edge_wei"] / 1e18, 6), "limit": p.gas_limit}
        placed = rd["bt"] + REACT
        preds = p.preds(0)
        # точка b0·mc — в блоке metacall сразу за ним
        if placed <= rd["b0"]:
            await self.reset(rd["b0"] - 1)
            await self.replay_block(rd["b0"], rd["i0"])
            if all([await pred_ok(self.f, pr) for pr in preds]):
                base, ts = await self.base_ts(rd["b0"])
                await self.redeploy(m.loan, p.to)
                # ревью 16.12: порядок в блоке Base — по ставке; победитель в том же b0 — впереди, если наш tip ниже
                ahead = d > 0 or p.tip_wei >= w["egp"] - base_w
                return row | {"at": "b0·mc", "ahead": ahead} | await self.execute(p, base, wpl, ts, _s.pools)
        # точки end·b — конец блока b = начало b+1
        for b in range(max(rd["b0"], placed - 1), w["bw"]):
            if await self.preds_up(preds, b):
                await self.reset(b)
                base, ts = await self.base_ts(b + 1)
                await self.redeploy(m.loan, p.to)
                ahead = b + 1 < w["bw"] or p.tip_wei >= w["egp"] - base_w      # блок b+1 = блок победителя → по tip
                return row | {"at": f"end·+{b - rd['b0']}", "ahead": ahead} | await self.execute(p, base, wpl, ts, _s.pools)
        # точка bw·pre — тот же блок перед победителем: вперёд только по tip
        if placed <= w["bw"]:
            await self.reset(w["bw"] - 1)
            await self.replay_block(w["bw"], w["iw"] - 1)
            oks = [await pred_ok(self.f, pr) for pr in preds]
            if all(oks):
                await self.redeploy(m.loan, p.to)
                return row | {"at": "bw·pre", "ahead": p.tip_wei >= w["egp"] - base_w} | await self.execute(p, base_w, wpl, ts_w, _s.pools)
            return row | {"at": None, "ahead": False, "false": [i for i, o in enumerate(oks) if not o]}
        return row | {"at": None, "ahead": False, "late": True}


def summary(rows: list[dict]) -> dict:
    done = [r for r in rows if "skip" not in r]
    out = {"winners": len(rows), "skipped": {}, "by_class": {}}
    for r in rows:
        if "skip" in r:
            out["skipped"][r["skip"]] = out["skipped"].get(r["skip"], 0) + 1
    for r in done:
        c = out["by_class"].setdefault(r["klass_w"], {"n": 0, "ahead": 0, "true_and_loss": 0, "net_eth": 0.0,
                                                      "late": 0, "planned_b0": 0, "limit_short": 0, "balance_short": 0})
        c["n"] += 1
        c["ahead"] += bool(r.get("ahead"))
        c["late"] += bool(r.get("late"))
        c["planned_b0"] += r.get("klass") == "b0"
        if r.get("at"):
            c["true_and_loss"] += r.get("net_eth", 0) <= 0
            c["limit_short"] += r.get("limit_ok") is False     # газ > лимита плана: в бою — откат «GL» (G18)
            c["balance_short"] += r.get("balance_ok") is False  # лимит × maxFee не влезает в баланс полосы
            c["net_eth"] = round(c["net_eth"] + (r.get("net_eth", 0) if r.get("ahead") else 0), 6)
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--fork", default="http://127.0.0.1:8548")
    ap.add_argument("--up", default="https://mainnet.base.org")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--balance-eth", type=float, default=0.35)       # баланс EOA полосы (§6 плана: 0.35–0.75)
    ap.add_argument("--reads", default="https://mainnet.base.org,https://base-mainnet.public.blastapi.io,"
                    "https://base.drpc.org", help="бесключевые архивы для чтений по кругу (16.12: Tenderly — 429 на IP)")
    ap.add_argument("--gas-mult", type=float, default=1.0, help="лимит газа плана × k (диагностика отката «GL»)")
    ap.add_argument("--only", default="", help="номера победителей через запятую (проба стенда), пусто — все")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "result.json"))
    a = ap.parse_args()
    rc, logs, inp = load_data(Path(a.data))
    ws, mliq = winners(rc, inp, a.n), market_liqs(rc)
    print(f"квитанций {len(rc)}, логов оракулов {len(logs)}, победителей к реплею {len(ws)}", flush=True)
    r = Replay(a)
    rows, t0 = [], time.time()
    skip = {int(x) for x in a.only.split(",") if x} if a.only else set()
    for i, w in enumerate(ws, 1):
        if skip and i not in skip:
            continue
        tw = time.time()
        print(f"[{i}/{len(ws)}] {w['tx']} …", flush=True)
        try:
            row = await r.one(w, logs, mliq)
        except Exception as e:                       # noqa: BLE001 — сбой одного победителя не роняет прогон
            row = {"tx": w["tx"], "skip": "ошибка", "err": f"{type(e).__name__}: {e}"[:300]}
        row["sec"] = round(time.time() - tw)
        rows.append(row)
        print(f"[{i}/{len(ws)}] {json.dumps(row, ensure_ascii=False, default=str)}", flush=True)
        Path(a.out).write_text(json.dumps({"summary": summary(rows), "rows": rows}, ensure_ascii=False, indent=1,
                                          default=str))
    s = summary(rows)
    print(f"\nИТОГ за {(time.time() - t0) / 60:.0f} мин: {json.dumps(s, ensure_ascii=False)}", flush=True)
    for n in (r.f.n, *r.read.nodes, *r.up.nodes):
        await n.close()


if __name__ == "__main__":
    import dataclasses as _dc
    import os as _os
    from dex import gates as _gd
    _X: list = []
    if _os.environ.get("L2DIAG"):                   # 17.12 вечер: допуск ворот со слоем 2 и без, по каждому вызову
        _sm = _gd.safe_move

        def _safe_move(legs, coll, states, floor_out, mids, p):
            x = _sm(legs, coll, states, floor_out, mids, p)
            if p.l2:
                x0 = _sm(legs, coll, states, floor_out, mids, _dc.replace(p, l2=False))
                pools_ = [a for lg in legs for a, _t in lg["hops"]]
                _X.append((round(x, 5), round(x0, 5), len(pools_),
                           [(states[a].venue, states[a].spacing, len(states[a].ticks or ())) for a in pools_][:2]))
            return x
        _gd.safe_move = _safe_move
    asyncio.run(main())
    if _X:
        import statistics as _s
        r = [a / b for a, b, *_ in _X if b > 0]
        print(f"L2DIAG вызовов {len(_X)}, x_l2/x_без: p10 {_s.quantiles(r, n=10)[0]:.2f} p50 {_s.median(r):.2f}, "
              f"x_l2 = 0 при x_без > 0: {sum(1 for a, b, *_ in _X if a == 0 < b)}")
        for row in sorted(_X, key=lambda t: (t[0] / t[1]) if t[1] else 9)[:25]:
            print("  ", row)
    from dex import gates as _g
    print("слой 2 не строится:", json.dumps(_g.L2_WHY, ensure_ascii=False))
