"""Приёмка S4 (б): стенд anvil — настоящий контракт, настоящая подписанная tx оператора, квитанция против симуляции.

Форк Gnosis на конце блока b0 (`--fork-block-number`) для событий с d ≥ 1: transmit блока b0 уже исполнен (HF < 1
по настоящей цене оракула), победитель — в b0 + d, его ещё нет. `--fork-transaction-hash` не годится: anvil
кладёт в первый добытый блок предшествующие tx И саму tx победителя (проверено 16.10 на 47 211 474) — стенд
стрелял бы после него. События d = 0 (победитель в одном блоке с transmit) стенд пропускает. Чужих адресов
не трогаем: деплой и админка — тестовый аккаунт anvil №0 (владелец), оператор — аккаунт №1.

Шаги: деплой AaveLiquidatorV5 → побайтовая сверка eth_getCode с `liquidator.runtime_code` (тот же код, что
у виртуального контракта симуляции) → setOperator / setSwapTarget → книга заёмщика на форке → Detector.predict
(под override тех же transmit — как живой триггер) → Shooter.on_detection в режиме live: план, симуляция уже
настоящим контрактом, подпись type 2, отправка → квитанция: статус, AaveLiquidated, профит на контракте против
профита симуляции, газ против лимита.

    python -m adapters.aave_v3.shot_fork --b0 47211474 [--b0 …] [--fork-url URL] [--port 8645]
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import subprocess
import time

from eth_abi import encode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3.shot import Shooter, swap_targets
from adapters.aave_v3.shot_replay import event_book
from core import config
from core.rpc import OK, Pool
from core.sender import Sender
from core.wallet import Operator
from triggers.chainlink_ocr.detect import Detection, Detector, Hit
from triggers.chainlink_ocr.feeds import feed_set
from triggers.chainlink_ocr.replay import ARCHIVE, FIXTURE, transmits_of

# стандартные ключи anvil (мнемоника test test … junk) — только для локального форка
ANVIL_KEYS = ["0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
              "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"]
SEL_BALANCE = bytes.fromhex("70a08231")


def start_anvil(fork_url: str, block: int, port: int, chain_id: int, log: str = "", cups: int = 60) -> subprocess.Popen:
    f = open(log, "w") if log else subprocess.DEVNULL
    # --compute-units-per-second: публичный узел режет 429 на подкачке слотов (симуляции параллельно)
    p = subprocess.Popen(["anvil", "--fork-url", fork_url, "--fork-block-number", str(block), "--chain-id",
                          str(chain_id), "--port", str(port), "--max-persisted-states", "50",
                          "--fork-retry-backoff", "500", "--retries", "10", "--timeout", "60000",
                          "--compute-units-per-second", str(cups)],
                         stdout=f, stderr=subprocess.STDOUT)
    rpc = Pool([f"http://127.0.0.1:{port}"], "anvil", timeout=30)
    for _ in range(120):
        if p.poll() is not None:
            raise RuntimeError(f"anvil вышел с кодом {p.returncode}")
        if rpc.block_number().status == OK:
            return p
        time.sleep(0.5)
    p.kill()
    raise RuntimeError("anvil не поднялся за 60 с")


def receipt(rpc: Pool, h: str, wait: float = 300) -> dict:
    t = time.time() + wait
    while time.time() < t:
        r = rpc.call("eth_getTransactionReceipt", [h])
        if r.status == OK and r.value:
            return r.value
        time.sleep(0.3)
    tx = rpc.call("eth_getTransactionByHash", [h])
    raise RuntimeError(f"нет квитанции {h} за {wait:.0f} с; tx: {str(tx.value)[:200] if tx.status == OK else tx.error}")


class Clock:
    """Время блоков форка = время события (+1 с на блок). Иначе anvil ставит «сейчас»: deadline выстрела истёк бы,
    а проценты по долгам набежали бы за месяцы между событием и прогоном."""
    def __init__(self, rpc: Pool, ts: int):
        self.rpc, self.ts = rpc, ts

    def next(self) -> int:
        self.ts += 1
        self.rpc.call("evm_setNextBlockTimestamp", [self.ts]).unwrap()
        return self.ts


CLOCK: Clock | None = None


def send_from(rpc: Pool, op: Operator, to: str | None, data: bytes, gas: int = 6_000_000) -> dict:
    CLOCK.next()
    base = int(rpc.get_block("latest").unwrap()["baseFeePerGas"], 16)
    raw, h = op.sign(to=to or "", data=data, nonce=op.take_nonce(), gas=gas, max_fee=2 * base + 10**9,
                     max_prio=10**9)
    r = rpc.call("eth_sendRawTransaction", ["0x" + raw.hex()])
    if r.status != OK:
        raise RuntimeError(f"отправка: {r.error}")
    rc = receipt(rpc, h)
    if rc["status"] != "0x1":
        raise RuntimeError(f"tx {h} ревертнулась")
    return rc


def balance_of(rpc: Pool, token: str, who: str, block="latest") -> int:
    r = rpc.eth_call(token, SEL_BALANCE + encode(["address"], [who]), block)
    return int.from_bytes(r.unwrap()[:32], "big")


def hf_of(net: config.Net, rpc: Pool, user: str, block) -> float:
    raw = rpc.eth_call(net.aave_pool, H.enc_account(user), block).unwrap()
    return H.decode_account(raw)[5] / H.WAD


def one(net: config.Net, rec: dict, fork_url: str, port: int, log: str = "") -> dict:
    out: dict = {"b0": rec["b0"], "pp": rec["pp"], "user": rec["user"], "winner_tx": rec["tx"]}
    t0 = time.time()
    if rec["d"] < 1:
        out["verdict"] = "d0_skip"
        return out
    proc = start_anvil(fork_url, rec["b0"], port, net.chain_id, log)
    try:
        rpc = Pool([f"http://127.0.0.1:{port}"], "anvil", timeout=60)
        head = rpc.block_number().unwrap()
        hb = rpc.get_block(head).unwrap()
        out["fork_head"] = head
        out["t_fork"] = round(time.time() - t0, 1)
        global CLOCK
        CLOCK = Clock(rpc, int(hb["timestamp"], 16))

        # 1) деплой + сверка кода
        owner, oper = Operator(ANVIL_KEYS[0], net.chain_id), Operator(ANVIL_KEYS[1], net.chain_id)
        owner.sync_nonce(rpc)
        rc = send_from(rpc, owner, None, L.creation_code(net.aave_pool, "", net.balancer_vault))
        addr = L.cs(rc["contractAddress"])
        code = rpc.call("eth_getCode", [addr, "latest"]).unwrap()
        want = L.runtime_code(net.aave_pool, "", net.balancer_vault, owner.address)
        out["contract"] = addr
        out["deploy_gas"] = int(rc["gasUsed"], 16)
        out["code_match"] = code.lower() == want.lower()
        if not out["code_match"]:
            a, b = bytes.fromhex(code[2:]), bytes.fromhex(want[2:])
            out["code_diff"] = [i for i in range(min(len(a), len(b))) if a[i] != b[i]][:20] + (
                [f"len {len(a)} vs {len(b)}"] if len(a) != len(b) else [])
        send_from(rpc, owner, addr, L.SEL_SET_OPERATOR + encode(["address", "bool"], [oper.address, True]), 100_000)
        targets = swap_targets(net)
        for t in targets:
            send_from(rpc, owner, addr, L.SEL_SET_TARGET + encode(["address", "bool"], [t, True]), 100_000)
        out["targets"] = len(targets)

        # 2) книга и детектор на форке (transmit уже в состоянии; override тех же transmit — как живой триггер)
        blk = rpc.block_number().unwrap()
        b = event_book(net, rpc, rec["user"], blk)
        if rec["user"] not in b.positions:
            out["verdict"] = "no_position"
            return out
        fs = feed_set(rpc, net.multicall3, net.aave_oracle, net.aave_pool, blk)
        trs = transmits_of(rec, set(fs))
        ts = CLOCK.ts + 1                                  # блок, в который войдёт выстрел
        det = Detector(net, book=b, pool=rpc, timeout=60, log=lambda m: None)
        prices: dict[str, int] = {}
        c, dbt, hf = det.predict([rec["user"]], trs, blk, ts, blk + 1, prices=prices)[rec["user"]]
        out["hf"] = hf / H.WAD
        out["hf_chain"] = hf_of(net, rpc, rec["user"], blk)
        if hf >= H.WAD:
            out["verdict"] = "hf_ge_1"
            return out
        d = Detection(blk + 1, ts, trs, prices=prices, t_seen=time.time())
        d.hits = [Hit(rec["user"], hf, b.positions[rec["user"]].hf, c, dbt)]

        # 3) выстрел: ядро в режиме live, настоящий контракт, подпись оператора, отправка в anvil
        oper.sync_nonce(rpc)
        live = dataclasses.replace(net, mode="live", liquidator=addr)
        logs: list[str] = []
        sh = Shooter(live, b, operator=oper, sender=Sender(rpc, timeout=30), pool=rpc, log=logs.append,
                     liquidator=addr, timeout=60)
        if not any(t.price for t in trs):
            out["verdict"] = "no_price"
            return out
        # anvil не возьмёт tx ниже своей базы — цена transmit должна её покрывать (на Gnosis так и есть, проверка)
        out["price_gwei"] = min(t.price for t in trs) / 1e9
        out["base_gwei"] = int(rpc.get_block("latest").unwrap()["baseFeePerGas"], 16) / 1e9
        CLOCK.ts = ts - 1
        CLOCK.next()                                       # выстрел добывается ровно в блоке ts
        # база газа блока выстрела = база b0 (в бою выстрел входит в блок transmit, база та же)
        rpc.call("anvil_setNextBlockBaseFeePerGas", [hb["baseFeePerGas"]]).unwrap()
        out["base_b0_gwei"] = int(hb["baseFeePerGas"], 16) / 1e9
        o = sh.on_detection(d)[0]
        out["log"] = logs[-1] if logs else ""
        out["verdict"] = o.verdict
        if not o.best:
            return out
        s = o.best
        out.update(pair=f"{s.plan.coll_sym}/{s.plan.debt_sym}", route=s.route.label,
                   flash="balancer" if s.flash == L.FLASH_BALANCER else "pool", sim_profit=s.profit,
                   sim_usd=round(s.usd, 2), min_profit=s.shot.min_profit, gas_limit=o.gas, sent=o.sent, tx=o.tx,
                   send=o.send, ms_sim=round(o.ms_sim))
        if not o.sent:
            return out

        # 4) квитанция против симуляции
        rc = receipt(rpc, o.tx)
        out["status"] = int(rc["status"], 16)
        out["gas_used"] = int(rc["gasUsed"], 16)
        out["mined_in"] = int(rc["blockNumber"], 16)
        ev = L.parse_logs(rc["logs"], addr)
        tr = "0x" + keccak(text="Transfer(address,address,uint256)").hex()
        out["transfers_from_contract"] = [(lg["address"].lower(), "0x" + lg["topics"][2][-40:], int(lg["data"], 16))
                                          for lg in rc["logs"] if lg["topics"] and lg["topics"][0] == tr
                                          and len(lg["topics"]) > 2 and lg["topics"][1][-40:] == addr[2:].lower()]
        out["event"] = {k: (list(v) if isinstance(v, tuple) else v) for k, v in ev.items()}
        # прибыль контракт сразу отдаёт владельцу: приход — по Transfer(контракт → владелец) токена долга
        got = sum(v for tok, to, v in out["transfers_from_contract"]
                  if tok == s.plan.debt.lower() and to == owner.address.lower())
        out["owner_got"] = got
        out["owner_usd"] = round(sh.usd(s.plan.debt, got, prices), 2)
        out["contract_left"] = {"debt": balance_of(rpc, s.plan.debt, addr), "coll": balance_of(rpc, s.plan.coll, addr)}
        if "liquidated" in ev and s.profit:
            out["profit_vs_sim"] = round(ev["liquidated"][2] / s.profit, 6)
        out["hf_after"] = hf_of(net, rpc, rec["user"], "latest")
        return out
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--b0", action="append", type=int, required=True)
    ap.add_argument("--fork-url", default=ARCHIVE[0])
    ap.add_argument("--port", type=int, default=8645)
    ap.add_argument("--out", default="")
    ap.add_argument("--anvil-log", default="")
    a = ap.parse_args()
    net = config.load(a.network)
    ev = {e["b0"]: e for e in json.load(gzip.open(FIXTURE, "rt"))}
    R = []
    for b0 in a.b0:
        try:
            r = one(net, ev[b0], a.fork_url, a.port, a.anvil_log)
        except Exception as e:                              # noqa: BLE001
            import traceback
            traceback.print_exc()
            r = {"b0": b0, "verdict": "err", "err": f"{type(e).__name__}: {str(e)[:300]}"}
        R.append(r)
        print(json.dumps(r, ensure_ascii=False, default=str))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(R, f, ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main()
