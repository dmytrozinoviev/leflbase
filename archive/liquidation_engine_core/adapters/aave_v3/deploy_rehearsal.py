"""Репетиция S5a на сегодняшнем блоке (16.10.2026): контракт, развёрнутый `deploy_gnosis.sh` на anvil-форке головы
Gnosis, + шок цены фида → ядро само строит и шлёт настоящие tx оператора по СЕГОДНЯШНИМ пулам и книге.

Исторический стенд S4 (`shot_fork.py`) доказал выстрел на блоках событий 2025–07.2026; пулы и агрегаторы с тех пор
менялись (30.07 — все агрегаторы). Здесь — то, что будет в сети завтра:

  1. живая цепь: агрегатор фида с цепи (feeds), цена × (1 − шок) → Detector.predict по всем заёмщикам снимка книги
     под override → позиции HF < 1 (как живой триггер на transmit с такой ценой);
  2. anvil: `anvil_setCode(агрегатор, fake_agg(новая цена))` — цена меняется в состоянии форка по-настоящему
     (симуляция ядра кладёт тот же код override'ом — совпадает); книга этих заёмщиков на форке;
  3. Shooter в режиме live: план → маршруты по снимку ликвидности → симуляция настоящим контрактом → подпись
     ключом оператора с ценой «transmit» → Sender → квитанции; профит события против симуляции, приход владельцу.

    anvil --fork-url https://rpc.gnosischain.com --chain-id 100 --port 8646 --max-persisted-states 50 \\
          --compute-units-per-second 60
    OWNER_KEY=<anvil 0> bash contracts/scripts/deploy_gnosis.sh --operator <anvil 1> --rpc http://127.0.0.1:8646 --go
    python -m adapters.aave_v3.deploy_rehearsal --rpc http://127.0.0.1:8646 --contract 0x… --key <anvil 1> \\
          --shock GNO=0.2 --shock ETH=0.2 --max 3
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import time
from pathlib import Path

from eth_abi import decode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3.book import Book
from adapters.aave_v3.shot import Shooter
from core import config
from core.codec import make_call_encoder
from core.rpc import OK, Pool
from core.sender import Sender
from core.wallet import Operator, require_coincurve
from triggers.chainlink_ocr.decode import Transmit
from triggers.chainlink_ocr.detect import Detection, Detector, Hit
from triggers.chainlink_ocr.feeds import feed_set
from triggers.chainlink_ocr.override import fake_agg

enc_answer = make_call_encoder("latestAnswer()")
TRANSFER = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


def wait_receipt(rpc: Pool, h: str, wait: float = 300) -> dict:
    t = time.time() + wait
    while time.time() < t:
        r = rpc.call("eth_getTransactionReceipt", [h])
        if r.status == OK and r.value:
            return r.value
        time.sleep(0.3)
    raise RuntimeError(f"нет квитанции {h}")


def shocked(net: config.Net, live: Pool, shocks: dict[str, float]) -> tuple[list[Transmit], dict[str, str]]:
    """Синтетические transmit: агрегатор пары с цепи, ответ = текущий × (1 − шок)."""
    head = live.block_number().unwrap()
    fs = feed_set(live, net.multicall3, net.aave_oracle, net.aave_pool, head)
    by_pair = {}
    for agg in fs:
        pair = net.feeds.get(agg) or net.feeds.get(agg.lower()) or ""
        by_pair[pair.split("/")[0]] = agg
    trs, names = [], {}
    for i, (sym, frac) in enumerate(shocks.items()):
        agg = by_pair[sym]
        cur = int.from_bytes(live.eth_call(agg, enc_answer(), head).unwrap()[:32], "big", signed=True)
        new = int(cur * (1 - frac))
        trs.append(Transmit(hash="0x" + f"{i + 1:064x}", aggregator=agg, answer=new, n_obs=0, ver="ocr2", idx=i,
                            price=0))
        names[agg] = f"{sym} {cur / 1e8:.4f} → {new / 1e8:.4f} (−{frac:.0%})"
    return trs, names


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--rpc", required=True, help="anvil-форк с развёрнутым контрактом")
    ap.add_argument("--contract", required=True)
    ap.add_argument("--key", required=True, help="ключ оператора (anvil №1)")
    ap.add_argument("--shock", action="append", default=[], help="СИМВОЛ=доля падения, напр. GNO=0.2")
    ap.add_argument("--max", type=int, default=3, help="позиций в выстрел (крупнейшие по долгу)")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    require_coincurve()
    net = config.load(a.network)
    live = Pool(net.rpc_read, "read", timeout=20)
    an = Pool([a.rpc], "anvil", timeout=120)
    contract = L.cs(a.contract)
    shocks = {k: float(v) for k, v in (s.split("=") for s in a.shock)}
    rep: dict = {"contract": contract, "shocks": shocks}

    # 1) кто уйдёт под HF < 1 — на живой цепи, тем же eth_call, что триггер
    trs, names = shocked(net, live, shocks)
    rep["feeds"] = names
    users = json.load(gzip.open(config.ROOT / "data" / "book.json.gz", "rt"))["borrowers"]
    head = live.block_number().unwrap()
    ts_live = int(live.get_block(head).unwrap()["timestamp"], 16) + int(net.block_s)
    pred = Detector(net, book=None, pool=live, timeout=60, log=lambda m: None).predict(users, trs, head, ts_live, head + 1)
    min_debt = float(net.book.get("min_debt_usd", 20)) * 1e8          # пыль (< $20, как книга) — не цель
    hits = sorted(((u, v) for u, v in pred.items() if v[1] >= min_debt and v[2] < H.WAD), key=lambda x: -x[1][1])
    rep["hits_live"] = len(hits)
    rep["hits_top"] = [(u, round(v[1] / 1e8, 2), round(v[2] / H.WAD, 4)) for u, v in hits[:10]]
    print(f"шок {names}: HF < 1 у {len(hits)} позиций; берём {min(a.max, len(hits))} крупнейших", flush=True)
    hits = hits[:a.max]
    if not hits:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return

    # 2) anvil: цена меняется в состоянии; книга этих заёмщиков на форке
    blk = an.block_number().unwrap()
    hb = an.get_block(blk).unwrap()
    ts = int(hb["timestamp"], 16) + int(net.block_s)
    for t in trs:
        an.call("anvil_setCode", [t.aggregator, fake_agg(t.answer, ts)]).unwrap()
    an.call("evm_mine", []).unwrap()
    blk = an.block_number().unwrap()
    ts = int(an.get_block(blk).unwrap()["timestamp"], 16) + int(net.block_s)
    book = Book(net, read=an, logs=an, log=lambda m: None, snap_path=Path("/dev/null"))
    book.load_reserves(blk)
    book.refresh([u for u, _ in hits], blk, book._prices(blk))
    base = int(an.get_block(blk).unwrap()["baseFeePerGas"], 16)
    price = max(2 * base, 10 ** 9)                     # «цена transmit»: anvil не возьмёт ниже базы
    trs = [dataclasses.replace(t, price=price) for t in trs]
    det = Detector(net, book=book, pool=an, timeout=120, log=lambda m: None)
    prices: dict[str, int] = {}
    pa = det.predict([u for u, _ in hits], trs, blk, ts, blk + 1, prices=prices)
    d = Detection(blk + 1, ts, trs, prices=prices, t_seen=time.time())
    d.hits = [Hit(u, pa[u][2], book.positions[u].hf if u in book.positions else 0, pa[u][0], pa[u][1])
              for u, _ in hits if u in pa and pa[u][2] < H.WAD]
    rep["hits_fork"] = [(h.user, round(h.debt_base / 1e8, 2), round(h.hf / H.WAD, 4)) for h in d.hits]

    # 3) выстрел ядром в режиме live
    op = Operator(a.key, net.chain_id)
    op.sync_nonce(an)
    owner = L.cs("0x" + an.eth_call(contract, make_call_encoder("owner()")(), "latest").unwrap()[12:32].hex())
    logs: list[str] = []
    sh = Shooter(dataclasses.replace(net, mode="live", liquidator=contract), book, operator=op,
                 sender=Sender(an, timeout=30), pool=an, log=logs.append, liquidator=contract, timeout=120)
    an.call("evm_setNextBlockTimestamp", [ts]).unwrap()
    t0 = time.time()
    outs = sh.on_detection(d)
    rep["t_build_s"] = round(time.time() - t0, 1)
    rep["log"] = logs
    rep["shots"] = []
    for o in outs:
        s = o.best
        r: dict = {"user": o.user, "verdict": o.verdict, "sent": o.sent, "tx": o.tx, "gas_limit": o.gas}
        if s:
            r.update(pair=f"{s.plan.coll_sym}/{s.plan.debt_sym}",
                     route=s.route.label, flash="balancer" if s.flash == L.FLASH_BALANCER else "pool",
                     sim_profit=s.profit, sim_usd=round(s.usd, 2), min_profit=s.shot.min_profit)
        if o.sent:
            rc = wait_receipt(an, o.tx)
            ev = L.parse_logs(rc["logs"], contract)
            got = sum(int(lg["data"], 16) for lg in rc["logs"]
                      if lg["topics"] and lg["topics"][0] == TRANSFER and len(lg["topics"]) > 2
                      and lg["topics"][1][-40:] == contract[2:].lower() and lg["topics"][2][-40:] == owner[2:].lower()
                      and s and lg["address"].lower() == s.plan.debt.lower())
            r.update(status=int(rc["status"], 16), gas_used=int(rc["gasUsed"], 16), block=int(rc["blockNumber"], 16),
                     nonce=int(an.call("eth_getTransactionByHash", [o.tx]).unwrap()["nonce"], 16),
                     event={k: (list(v) if isinstance(v, tuple) else v) for k, v in ev.items()}, owner_got=got,
                     owner_usd=round(sh.usd(s.plan.debt, got, prices), 2) if s else 0)
            if "liquidated" in ev and s and s.profit:
                r["profit_vs_sim"] = round(ev["liquidated"][2] / s.profit, 6)
        rep["shots"].append(r)
        print(json.dumps(r, ensure_ascii=False, default=str), flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
