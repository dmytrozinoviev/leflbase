"""Канарейка: `liquidate` по здоровой позиции → `AaveSkipped(reason=1)` (S5a, 16.10.2026).

Проверяет в сети весь путь «ключ оператора → подпись ядра → узлы отправки → контракт → precheck пула» за ≈ 150–170k
газа (≈ 0.0002 xDAI при 1 gwei): контракт видит HF ≥ 1 и выходит до флеша, ничего не занимая. Приёмка S5b (боевая tx после
деплоя) и основа канарейки S6 (на каждый K-й transmit — замер места в блоке transmit).

    python -m adapters.aave_v3.canary                     # сухо: позиция, checkLiquidatable, оценка газа, подпись
    python -m adapters.aave_v3.canary --go                # отправить (OPERATOR_KEY из .env, контракт из toml)
    python -m adapters.aave_v3.canary --rpc http://127.0.0.1:8645 --contract 0x… --key 0x… --go   # репетиция anvil

Позиция: заёмщик из Borrow последних блоков с долгом и HF ≥ 1.1 (или `--user`). Для reason = 1 пары залог / долг
не важны — precheck проверяет «долг > 0» и «HF < 1» раньше резервов; берём WETH / GNO.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time

from eth_abi import decode, encode
from eth_utils import keccak

from adapters.aave_v3 import liquidator as L
from core import config
from core.multicall import aggregate
from core.rpc import OK, Pool
from core.sender import Sender
from core.wallet import Operator, require_coincurve

TOPIC_BORROW = "0x" + keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)").hex()
SEL_UAD = keccak(text="getUserAccountData(address)")[:4]
SEL_UCFG = keccak(text="getUserConfiguration(address)")[:4]
WAD = 10 ** 18


def pick_user(net: config.Net, rpc: Pool, logs: Pool, blocks: int = 50_000, min_hf: float = 1.1,
              snap=None) -> tuple[str, float, float]:
    """(заёмщик, долг $, HF) — позиция с наименьшим числом резервов (газ канарейки: precheck = getUserAccountData
    пула обходит резервы заёмщика — 1 залог + 1 долг ≈ 150–170k, 7 резервов ≈ 330k, anvil 16.10), среди них крупнейший
    долг с HF ≥ min_hf (не исчезнет между выбором и блоком). Заёмщики — из снимка книги (`data/book.json.gz`);
    без снимка — из Borrow последних `blocks`. 🔴 Borrow-окно одно не годится: 16.10 за 50k блоков 6 093 Borrow дали
    4 адреса, все с долгом 0 (боты: заём и возврат в одной tx), а настоящие заёмщики занимают редко."""
    users: list[str] = []
    try:
        with gzip.open(snap or config.ROOT / "data" / "book.json.gz", "rt") as f:
            snap = json.load(f)
        if snap.get("chain") == net.chain_id:
            users = snap["borrowers"]
    except (OSError, ValueError):
        pass
    head = rpc.block_number().unwrap()
    if not users:
        r = logs.call("eth_getLogs", [{"address": net.aave_pool, "topics": [TOPIC_BORROW],
                                       "fromBlock": hex(max(0, head - blocks)), "toBlock": hex(head)}], timeout=30)
        users = sorted({"0x" + lg["topics"][2][-40:] for lg in r.unwrap()})
    calls = [(net.aave_pool, sel + encode(["address"], [u])) for u in users for sel in (SEL_UAD, SEL_UCFG)]
    out = aggregate(rpc, net.multicall3, calls, head, parallel=False)
    best = None
    for i, u in enumerate(users):
        raw, cfg = out[2 * i], out[2 * i + 1]
        if not raw or not cfg:
            continue
        _, debt, _, _, _, hf = decode(["uint256"] * 6, raw)
        if not debt or hf / WAD < min_hf:
            continue
        key = (-bin(int.from_bytes(cfg[:32], "big")).count("1"), debt)
        if best is None or key > best[0]:
            best = (key, u, debt, hf)
    if best is None:
        raise RuntimeError(f"нет заёмщика с долгом и HF ≥ {min_hf} среди {len(users)}")
    return L.cs(best[1]), best[2] / 1e8, best[3] / WAD


def shot_for(net: config.Net, user: str, deadline: int = 0) -> L.Shot:
    """Шот канарейки: без флеша и выхода — до них контракт не дойдёт (precheck → AaveSkipped)."""
    return L.Shot(collateral=net.tokens["WETH"].address, debt=net.tokens["GNO"].address, user=user,
                  debt_to_cover=L.MAX, flash_amount=0, flash_source=L.FLASH_NONE, min_profit=0, deadline=deadline)


def wait_receipt(rpc: Pool, h: str, wait: float = 120) -> dict:
    t = time.time() + wait
    while time.time() < t:
        r = rpc.call("eth_getTransactionReceipt", [h])
        if r.status == OK and r.value:
            return r.value
        time.sleep(0.5)
    raise RuntimeError(f"нет квитанции {h} за {wait:.0f} с")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--rpc", default="", help="один узел на всё (anvil); иначе пулы сети")
    ap.add_argument("--contract", default="")
    ap.add_argument("--key", default="", help="ключ оператора (иначе OPERATOR_KEY из .env)")
    ap.add_argument("--user", default="")
    ap.add_argument("--gwei", type=float, default=0.0, help="цена газа; 0 = eth_gasPrice узла")
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()

    net = config.load(a.network)
    require_coincurve()
    contract = L.cs(a.contract or net.liquidator or sys.exit("нет контракта: --contract или [contract] liquidator"))
    key = a.key or net.operator_key or sys.exit("нет ключа оператора: --key или OPERATOR_KEY в .env")
    if a.rpc:
        rpc = logs = send = Pool([a.rpc], "one", timeout=30)
    else:
        rpc, logs, send = (Pool(net.rpc_read, "read", timeout=10), Pool(net.rpc_logs, "logs", timeout=30),
                           Pool(net.rpc_send, "send", timeout=5))
    op = Operator(key, net.chain_id)
    out: dict = {"contract": contract, "operator": op.address}

    if a.user:
        user = L.cs(a.user)
        raw = rpc.eth_call(net.aave_pool, SEL_UAD + encode(["address"], [user])).unwrap()
        _, debt, _, _, _, hf = decode(["uint256"] * 6, raw)
        out.update(user=user, debt_usd=round(debt / 1e8, 2), hf=round(hf / WAD, 4))
    else:
        # выбор — по живым узлам и при репетиции (anvil не тянет тысячи холодных чтений за таймаут)
        user, d, hf = pick_user(net, Pool(net.rpc_read, "read", timeout=15), Pool(net.rpc_logs, "logs", timeout=30))
        out.update(user=user, debt_usd=round(d, 2), hf=round(hf, 4))
    s = shot_for(net, user)
    reason = rpc.eth_call(contract, L.SEL_CHECK + encode(["address"] * 3, [s.collateral, s.debt, user])).unwrap()
    out["checkLiquidatable"] = int.from_bytes(reason[:32], "big")
    if out["checkLiquidatable"] != 1:
        print(json.dumps(out, ensure_ascii=False))
        sys.exit("checkLiquidatable ≠ 1 (SKIP_HEALTHY) — канарейка не по здоровой позиции")

    data = s.calldata()
    est = rpc.call("eth_estimateGas", [{"from": op.address, "to": contract, "data": "0x" + data.hex()}])
    if est.status != OK:
        out["estimate_err"] = est.error
        print(json.dumps(out, ensure_ascii=False))
        sys.exit("eth_estimateGas не прошёл (оператор не в operators? нет кода?)")
    gas_est = int(est.value, 16)
    price = int(a.gwei * 1e9) if a.gwei else int(rpc.call("eth_gasPrice", []).unwrap(), 16)
    bal = rpc.balance(op.address).unwrap()
    out.update(gas_est=gas_est, gwei=round(price / 1e9, 4), balance_xdai=round(bal / 1e18, 6))
    if not a.go:
        out["verdict"] = "dry"
        print(json.dumps(out, ensure_ascii=False))
        return

    op.sync_nonce(rpc if a.rpc else send, *([] if a.rpc else [rpc]))
    gas = gas_est * 2                                   # платится израсходованный, лимит — запас
    raw, h = op.sign(to=contract, data=data, nonce=op.take_nonce(), gas=gas, max_fee=price, max_prio=price)
    rep = Sender(send, timeout=5).broadcast(raw)
    out.update(tx=h, send=rep.summary())
    if not rep.ok:
        print(json.dumps(out, ensure_ascii=False, default=str))
        sys.exit("ни один узел не принял tx")
    rc = wait_receipt(rpc, h)
    ev = L.parse_logs(rc["logs"], contract)
    gu = int(rc["gasUsed"], 16)
    eff = int(rc.get("effectiveGasPrice", hex(price)), 16)
    out.update(status=int(rc["status"], 16), block=int(rc["blockNumber"], 16), gas_used=gu,
               cost_xdai=round(gu * eff / 1e18, 8), event={k: (list(v) if isinstance(v, tuple) else v) for k, v in ev.items()})
    skipped = ev.get("skipped")
    out["verdict"] = "PASS" if out["status"] == 1 and skipped == L.SKIP[1] else "FAIL"
    print(json.dumps(out, ensure_ascii=False, default=str))
    sys.exit(0 if out["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    main()
