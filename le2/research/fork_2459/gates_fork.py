"""Форк cbXRP 2459 (10.11, блок разлока 55672832, Atlas взял 1 из 30) — ворота le2 против вектора v1 «0 из 24».

v1 (`archive/liquidation_engine_base/scripts/fork_2459/`): одиночки за VTS2 с условиями на √P пулов маршрута; в
контрольных точках блока (после idx 6 / 12 / 23 / 37) «условие истинно, а tx в минус» — 0 из 24. Здесь то же на коде
le2: пулы — `dex/pools` с форка, план — `dex/router.Book` (своя книга на цель, как SS3), ставка — `exec/bid` (класс
хвоста), ворота — `dex/gates` (√P по тикам; L — если `[gate] l_min_frac` > 0), страж долга — `protocols/morpho/encode`,
исполнение — **Lite V3** (`contracts/out`), развёрнутый на форке от impersonate-адреса. Попутно — газ Lite V3 на
реальных пулах (план сессий: ≤ 300k на ногу).

Запуск — только на сервере (`run.sh`: anvil у блока 55672831 через бесключевой архив, малыми дозами). На цепь ничего не
шлём: всё — в anvil.
  python -m research.fork_2459.gates_fork --fork http://127.0.0.1:8547 --up https://base-rpc.publicnode.com
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from eth_abi import decode as abi_decode, encode as abi_encode
from eth_utils import keccak


import dex.pools
import oracle.aggregators
import protocols.morpho.book
from chain import multicall
from chain.rpc import FAIL, Node, Pool
from dex import gates
from dex.pools import Pools
from dex.router import Book, Params
from exec.bid import bid, classes
from ops import config
from protocols.morpho import math as M
from protocols.morpho.encode import (collateral_min_predicate, collateral_predicate, encode_lite_v3, guard_predicate,
                                     route_legs)

D = Path(__file__).resolve().parent
ROOT = D.parents[1]
BLK = 55672832                                   # блок разлока (metacall Atlas — idx 2)
MID = "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109"   # cbXRP/USDC
# Свой адрес на форке (не полоса v1 0x1cd78507…: её tx idx 6 в этом блоке — повтор упал бы на nonce, ревью 15.12)
LANE = "0x0000000000000000000000000000000000e22459"
ETH_USD = 2017.0                                 # как в v1 (10.11)
GAS_BASE = 185_000                               # Lite: обвязка tx (v1 V6_LITE_GAS_BASE), ноги — модель роутера
GAS_LIMIT_MULT = 1.35
CHECK = (6, 12, 23, 37)
GW = 10 ** 9
T_LIQ = "0x" + keccak(text="BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)").hex()
T_SKIP = "0x" + keccak(text="BatchSkipped(bytes32,uint8,uint256,uint256,uint256)").hex()


def sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


PATIENT_TRIES = 12                 # 429 / таймаут публичного архива: ждать 15 с → 10 мин, а не пропускать (реплей 16.12)


def _transient(err: str) -> bool:
    e = err.lower()
    return any(w in e for w in ("429", "rate limit", "max retries", "timeout", "timed out", "temporar", "502", "503",
                                "504", "connection", "disconnect", "failed to fetch"))


class PatientPool(Pool):
    """Пул стенда: сбой узла (429, таймаут) — пауза с ростом и повтор; вердикт (NEG) — сразу."""

    async def call(self, method: str, params: list, timeout: float | None = None, nodes=None):
        r = None
        for k in range(PATIENT_TRIES):
            for n in self.nodes:
                n.fail_until = 0.0
            r = await super().call(method, params, timeout, nodes)
            if r.status != FAIL:
                return r
            await asyncio.sleep(min(600, 15 * 2 ** k))
        return r


class Fork:
    def __init__(self, url: str):
        self.n = Node(url, timeout=900, pool="fork")

    async def __call__(self, method: str, params: list):
        """Ошибка anvil из-за архива (429 / таймаут при `anvil_reset` и холодном чтении) — пауза и повтор."""
        for k in range(PATIENT_TRIES):
            r = await self.n.call(method, params, timeout=900)
            if r.ok:
                return r.value
            if not _transient(r.error or "") or k == PATIENT_TRIES - 1:
                raise RuntimeError(f"{method}: {r.error}")
            await asyncio.sleep(min(600, 15 * 2 ** k))

    async def call(self, to: str, data: bytes, block="latest") -> bytes:
        return bytes.fromhex((await self("eth_call", [{"to": to, "data": "0x" + data.hex()}, block]))[2:])

    async def send(self, tx: dict) -> dict:
        h = await self("eth_sendTransaction", [tx])
        for _ in range(600):
            rc = await self("eth_getTransactionReceipt", [h])
            if rc:
                return rc
            await asyncio.sleep(0.5)
        raise RuntimeError(f"нет квитанции {h}")

    async def stamp(self, ts: int) -> None:
        """Время блока разлока для каждой tx (как v1); если anvil не примет равное время — идёт своими часами
        (проценты Morpho чуть плывут; в журнале видно по status/профиту)."""
        try:
            await self("evm_setNextBlockTimestamp", [ts])
        except RuntimeError:
            pass

    async def send_raw(self, raw: str, ts: int) -> dict:
        await self.stamp(ts)
        return await self._wait(await self("eth_sendRawTransaction", [raw]))

    async def send_as(self, t: dict, ts: int) -> dict:
        """Повтор чужой tx из полного блока от имени отправителя (anvil_impersonateAccount): бесключевые архивы Base не
        отдают сырые tx старых блоков (publicnode — только с токеном, у остальных метода нет). На состояние — то же,
        что сырая tx (nonce, газ, цена, данные те же); другой только хэш."""
        await self("anvil_impersonateAccount", [t["from"]])
        tx = {k: t[k] for k in ("from", "to", "value", "gas", "nonce") if t.get(k) is not None}
        tx["data"] = t.get("input") or t.get("data") or "0x"
        if t.get("maxFeePerGas"):
            tx["maxFeePerGas"], tx["maxPriorityFeePerGas"] = t["maxFeePerGas"], t["maxPriorityFeePerGas"]
        else:
            tx["gasPrice"] = t["gasPrice"]
        for k in ("accessList", "authorizationList"):
            if t.get(k):
                tx[k] = t[k]
        await self.stamp(ts)
        try:
            return await self._wait(await self("eth_sendTransaction", [tx]))
        finally:
            await self("anvil_stopImpersonatingAccount", [t["from"]])

    async def _wait(self, h: str) -> dict:
        for _ in range(600):
            rc = await self("eth_getTransactionReceipt", [h])
            if rc:
                return rc
            await asyncio.sleep(0.5)
        raise RuntimeError(f"нет квитанции {h}")


SLOW_BATCH, SLOW_TIMEOUT = 30, 900.0


async def _slow_aggregate(pool, mc: str, calls: list, block: int, batch: int = 150, timeout: float = 15.0,
                          state: dict | None = None) -> list:
    """Пачки по SLOW_BATCH строго по одной (ядро шлёт их разом — на anvil они стоят в одной очереди к архиву и
    все упираются в таймаут, реплей 15.12: `aggregate3 30 … TimeoutError`); долгие чтения — в лог."""
    t0, out = time.monotonic(), []
    for i in range(0, len(calls), SLOW_BATCH):
        out += await multicall.aggregate(pool, mc, calls[i:i + SLOW_BATCH], block, batch=SLOW_BATCH,
                                         timeout=SLOW_TIMEOUT, state=state)
    dt = time.monotonic() - t0
    if dt > 5:
        print(f"  · чтение {len(calls)} вызовов @ {block}: {dt:.0f} с", flush=True)
    return out


def slow_fork_reads() -> None:
    """Стенд: anvil подтягивает холодное хранилище из архива медленно — multicall ядра (таймаут 15 с, пачки 150 разом)
    не дожидается. Только для стендов: малые пачки по одной и долгий таймаут; ядро не тронуто."""
    dex.pools.aggregate = protocols.morpho.book.aggregate = oracle.aggregators.aggregate = _slow_aggregate


async def pred_ok(f: Fork, pr: dict) -> bool:
    q = pr["params"]
    v = int(await f("eth_getStorageAt", [q["address"], q["slot"], "latest"]), 16)
    if "mask" in q:
        v &= int(q["mask"], 16)
    x = int(q["value"], 16)
    return {">=": v >= x, "<=": v <= x, ">": v > x, "<": v < x, "=": v == x, "!=": v != x}[q["op"]]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fork", default="http://127.0.0.1:8547")
    ap.add_argument("--up", default="https://base-rpc.publicnode.com")
    ap.add_argument("--out", default=str(D / "result.json"))
    a = ap.parse_args()
    slow_fork_reads()
    cfg = config.load()
    f, up = Fork(a.fork), Pool([a.up, "https://mainnet.base.org"], "up", timeout=60)
    morpho, mc = cfg.morpho.address.lower(), cfg.chain.multicall3
    t0 = time.time()

    # ── блок разлока: сырые tx по порядку (депозиты L1 не повторяются) ──
    blk = (await up.get_block(BLK, full=True)).value
    ts, base = int(blk["timestamp"], 16), int(blk["baseFeePerGas"], 16)
    txs = []
    for t in blk["transactions"]:
        if t.get("type") == "0x7e":
            continue
        idx = int(t["transactionIndex"], 16)
        txs.append((idx, t, t["from"], int(t.get("maxPriorityFeePerGas") or t.get("gasPrice") or "0x0", 16)))
    print(f"блок {BLK}: ts {ts}, base {base / GW:.4f} gwei, tx к повтору {len(txs)}", flush=True)

    # ── рынок и цели (состояние ДО блока) ──
    w = await f.call(morpho, sel("idToMarketParams(bytes32)") + bytes.fromhex(MID[2:]))
    loan, coll, oracle, irm, lltv = abi_decode(["address", "address", "address", "address", "uint256"], w)
    mp = (loan, coll, oracle, irm, lltv)
    mk = abi_decode(["uint128"] * 6, await f.call(morpho, sel("market(bytes32)") + bytes.fromhex(MID[2:])))
    tba, tbs = mk[2], mk[3]
    price_sel = sel("price()")
    p_old = int.from_bytes(await f.call(oracle, price_sel), "big")
    snap = await f("evm_snapshot", [])
    for idx, raw, _fr, _tip in txs:
        if idx > 2:
            break
        await f.send_as(raw, ts)
    p_new = int.from_bytes(await f.call(oracle, price_sel), "big")
    await f("evm_revert", [snap])
    print(f"oracle {p_old} → {p_new} после разлока (×{p_new / p_old:.6f})", flush=True)
    bor = json.loads((D / "borrowers_2459.json").read_text())

    # ── пулы с форка (√P, L, тики) ──
    table = [{"pool": p["pool"], "venue": p["venue"]} for p in json.loads((D / "pools_xrp.json").read_text())]
    read = Pool([a.fork], "fork-read", timeout=900)
    pools = Pools(read, mc, table, window_ticks=cfg.dex.window_ticks)
    b0 = BLK - 1
    await pools.load_static(b0)
    await pools.refresh(b0)
    await pools.refresh_ticks(b0)
    now = time.time()
    for p in pools.pools.values():
        p.ts = p.ticks_ts = now if p.ticks is not None else 0.0
    print(f"пулы: {sum(1 for p in pools.pools.values() if p.ticks is not None)}/{len(table)} с тиками "
          f"за {time.time() - t0:.0f} с", flush=True)

    # ── Lite V3 на форке ──
    art = json.loads((ROOT / "contracts/out/MorphoLiteLiquidatorV3.sol/MorphoLiteLiquidatorV3.json").read_text())
    await f("anvil_impersonateAccount", [LANE])
    await f("anvil_setBalance", [LANE, hex(10 ** 18)])
    rc = await f.send({"from": LANE, "data": art["bytecode"]["object"] + abi_encode(["address"], [morpho]).hex(),
                       "gas": hex(8_000_000)})
    lite = rc["contractAddress"]
    await f.send({"from": LANE, "to": lite, "gas": hex(200_000),
                  "data": "0x" + (sel("approveMorpho(address,bool)") + abi_encode(["address", "bool"], [loan, True])).hex()})
    print(f"Lite V3 на форке: {lite}", flush=True)

    # ── планы одиночек: роутер → ставка (хвост) → ворота + страж ──
    gp = gates.GateParams(**cfg.gate.model_dump())
    rp = Params(mids=tuple(cfg.dex.mids), max_age_s=1e9)
    tail = classes(cfg.bid)["tail"]
    usdc_per_wei = ETH_USD * 1e6 / 1e18
    singles, why = [], {}
    for b, prize, _idx, _frm in bor:
        b = b.lower()
        pos = abi_decode(["uint256", "uint128", "uint128"],
                         await f.call(morpho, sel("position(bytes32,address)") + bytes.fromhex(MID[2:])
                                      + abi_encode(["address"], [b])))
        q = M.quote(pos[2], pos[1], tba, tbs, p_new, lltv)
        if q["seized"] <= 0 or M.healthy(pos[2], pos[1], tba, tbs, p_new, lltv):
            why["здорова"] = why.get("здорова", 0) + 1
            continue
        rpc_ = q["repaid_assets"] / q["seized"]
        plan = Book(pools, rp, now).plan(coll.lower(), loan.lower(), q["seized"], rpc_, (base + 50 * GW) * usdc_per_wei)
        if not plan["legs"]:
            why["маршрут"] = why.get("маршрут", 0) + 1
            continue
        part = plan["seized"]
        repaid = part * rpc_
        gas_exp = GAS_BASE + plan["gas"]
        limit = int(gas_exp * GAS_LIMIT_MULT)
        edge_wei = int((plan["out"] - repaid) / usdc_per_wei)
        bd = bid(edge_wei, limit, tail, floor_wei=int(cfg.vt.tip_floor_gwei * GW), balance_wei=35 * 10 ** 16,
                 base_wei=base, l1_fee_wei=0, basefee_mult=cfg.vt.basefee_mult, reserve_pct=cfg.vt.reserve_pct,
                 gas_spend=gas_exp)
        if bd.tip_wei <= 0:
            why[f"ставка: {bd.why}"] = why.get(f"ставка: {bd.why}", 0) + 1
            continue
        floor_out = repaid + gas_exp * (base + bd.tip_wei) * usdc_per_wei + 1e6
        g = gates.gate(plan["legs"], coll.lower(), pools.pools, floor_out, cfg.dex.mids, gp)
        if g is None:
            why["ворота"] = why.get("ворота", 0) + 1
            continue
        frac = part / q["seized"]
        seized = M.shot_seized(q["seized"], part, pos[2])         # 16.12: размер от ядра (0 больше не «вся позиция»)
        preds = [guard_predicate(morpho, MID, b, pos[1], frac), collateral_predicate(morpho, MID, b, pos[2]),
                 collateral_min_predicate(morpho, MID, b, seized)] + g[1]          # набор стражей — как у M1
        data = encode_lite_v3(mp, b, seized, 0, route_legs(plan["legs"]))
        singles.append({"b": b, "prize": prize, "tip": bd.tip_wei, "limit": limit, "gas_exp": gas_exp, "x": g[0],
                        "legs": len(plan["legs"]), "hops": sum(len(l["hops"]) for l in plan["legs"]),
                        "part": round(frac, 4), "preds": preds, "data": data})
    print(f"одиночек {len(singles)}; отсеяно {why}", flush=True)
    for s in singles:
        print(f"  {s['b'][:10]} ${s['prize']:,.0f} tip {s['tip'] / GW:.1f} gwei x={s['x']:.4f} ног {s['legs']} "
              f"хопов {s['hops']} доля {s['part']} лимит {s['limit']:,} условий {len(s['preds'])}", flush=True)

    async def try_single(s: dict) -> tuple[str, float, float, int]:
        sn = await f("evm_snapshot", [])
        try:
            await f.stamp(ts)
            rc = await f.send({"from": LANE, "to": lite, "data": "0x" + s["data"].hex(), "gas": hex(s["limit"]),
                               "maxPriorityFeePerGas": hex(s["tip"]), "maxFeePerGas": hex(s["tip"] + 4 * base + GW)})
        finally:
            await f("evm_revert", [sn])
        gas = int(rc["gasUsed"], 16)
        gas_usd = gas * (s["tip"] + base) / 1e18 * ETH_USD
        prof, took = 0.0, False
        for lg in rc["logs"]:
            if lg["address"].lower() == lite.lower() and lg["topics"][0] == T_LIQ:
                wds = abi_decode(["uint256"] * 5, bytes.fromhex(lg["data"][2:]))
                took, prof = wds[1] > 0, wds[4] / 1e6
        what = "взяли" if took else ("ОТКАТ" if rc["status"] == "0x0" else "пусто")
        return what, prof, gas_usd, gas

    rows = []
    for idx, raw, frm, tip in txs:
        rc = await f.send_as(raw, ts)
        if idx not in CHECK:
            continue
        print(f"\n== после idx {idx} (от {frm[:10]}, tip {tip / GW:.1f} gwei, status {rc['status']})", flush=True)
        for s in singles:
            oks = [await pred_ok(f, pr) for pr in s["preds"]]
            verdict = all(oks)
            what, prof, gas_usd, gas = await try_single(s)
            net = prof - gas_usd
            flag = ("✅" if (verdict and net > 0) or (not verdict and net <= 0)
                    else ("⚠ упустили бы" if not verdict else "❌ УСЛОВИЯ ИСТИННЫ, А МИНУС"))
            print(f"   {s['b'][:10]}: условия {'ИСТИННЫ' if verdict else 'ложны ' + str([i for i, o in enumerate(oks) if not o])}"
                  f" | tx {what} профит ${prof:,.2f} газ ${gas_usd:,.2f} ({gas:,}; на ногу {gas // max(1, s['legs']):,})"
                  f" нетто ${net:,.2f} {flag}", flush=True)
            rows.append({"idx": idx, "b": s["b"], "verdict": verdict, "what": what, "profit": prof, "gas_usd": gas_usd,
                         "gas": gas, "legs": s["legs"], "hops": s["hops"], "net": net})
    bad = [r for r in rows if r["verdict"] and r["net"] <= 0]
    miss = [r for r in rows if not r["verdict"] and r["net"] > 0]
    good = [r for r in rows if r["verdict"] and r["net"] > 0]
    took = [r for r in rows if r["what"] == "взяли"]
    summary = {"checks": len(rows), "true_and_loss": len(bad), "false_but_profit": len(miss), "true_and_profit": len(good),
               "net_true": round(sum(r["net"] for r in rows if r["verdict"]), 2),
               "gas_per_leg_max": max((r["gas"] // max(1, r["legs"]) for r in took), default=0),
               "gas_1leg_1hop": sorted(r["gas"] for r in took if r["legs"] == 1 and r["hops"] == 1),
               "singles": len(singles), "dropped": why, "gate": cfg.gate.model_dump(), "minutes": round((time.time() - t0) / 60, 1)}
    print(f"\nИТОГ: проверок {summary['checks']}; истинно и минус — {summary['true_and_loss']} (v1: 0 из 24); "
          f"ложно, а был бы плюс — {summary['false_but_profit']}; истинно и плюс — {summary['true_and_profit']} "
          f"(нетто ${summary['net_true']:,.2f}); газ Lite V3 на ногу ≤ {summary['gas_per_leg_max']:,}", flush=True)
    Path(a.out).write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1))
    for n in (f.n, *read.nodes, *up.nodes):
        await n.close()


if __name__ == "__main__":
    asyncio.run(main())
