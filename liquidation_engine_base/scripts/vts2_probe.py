"""VTS2 проба (07.11): секвенсер Base принимает условие validity tx на слот ЧУЖОГО контракта (Morpho position) в AND
с условием на агрегатор; невключённая tx не стоит газа; ложная голова цепочки nonce блокирует хвост.

Полоса — KEY_3 (MORPHO_OPERATOR_KEY_3, вторая полоса VT6). Tx — перевод 0 самому себе, 21k газа, tip 0.001 gwei.
Слот Morpho: position[id][borrower] = keccak(borrower · keccak(id · 2)); +1 = borrowShares (младшие 128) | collateral.

usage: vts2_probe.py <.env>
"""
from __future__ import annotations

import re
import sys
import time

from eth_account import Account
from web3 import Web3

sys.path.insert(0, "/opt/le-base")
from services import validity_tx as vt  # noqa: E402

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
AGG_CBXRP = Web3.to_checksum_address("0xfa9ebd1fc381c5babb495bb53664ae9b6665e4e4")   # Dual cbXRP (VT6)
LIQ = "0x" + Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
LOW128 = (1 << 128) - 1
w = Web3(Web3.HTTPProvider("https://base-rpc.publicnode.com", request_kwargs={"timeout": 20}))


def env(path: str) -> dict:
    out = {}
    for line in open(path):
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            out[m[1]] = m[2].split(" #")[0].strip().strip('"')
    return out


def pos_slot(mid: bytes, borrower: str) -> int:
    inner = Web3.keccak(mid + (2).to_bytes(32, "big"))
    return int.from_bytes(Web3.keccak(bytes(12) + bytes.fromhex(borrower[2:]) + inner), "big") + 1


def main() -> int:
    e = env(sys.argv[1])
    acc = Account.from_key(e["MORPHO_OPERATOR_KEY_3"])
    assert acc.address.lower().startswith("0xedbd00e5"), acc.address
    # реальная открытая позиция: заёмщики, частично ликвидированные в 2325 (блок 54155415)
    logs = w.eth.get_logs({"address": MORPHO, "fromBlock": 54155415, "toBlock": 54155415, "topics": [LIQ]})
    mid = bor = None
    shares = 0
    for lg in logs:
        m_ = bytes(lg["topics"][1]); b_ = Web3.to_checksum_address("0x" + bytes(lg["topics"][3])[-20:].hex())
        s_ = int.from_bytes(w.eth.get_storage_at(MORPHO, pos_slot(m_, b_)), "big") & LOW128
        if s_ > shares:
            mid, bor, shares = m_, b_, s_
    slot = pos_slot(mid, bor)
    print(f"позиция {bor} рынок 0x{mid.hex()[:10]} borrowShares {shares}")
    agg = AGG_CBXRP
    hot = int.from_bytes(w.eth.get_storage_at(agg, vt.DUAL_HOTVARS_SLOT), "big")
    sec = (hot >> vt.SECONDARY_BIT) & vt.U32
    print(f"агрегатор {agg} secondary={sec}")
    p_true_m = vt.pred_storage(MORPHO, slot, ">=", max(1, shares // 2), LOW128)
    p_false_m = vt.pred_storage(MORPHO, slot, ">=", shares * 1000 + 1, LOW128)
    p_true_a = vt.unlock_predicate(agg, sec)                 # secondary ≥ текущего — истинно
    base = int(w.eth.get_block("latest")["baseFeePerGas"])
    tip = 1_000_000

    seq = [0]

    def tx(nonce):
        # каждая tx — своя ставка: одинаковые байты = тот же хэш, секвенсер считает её «известной» со старым условием
        # (первый прогон 07.11 07:04: T1/T3/T4 — один хэш 0xee18…, T3 «принята», но не включилась)
        seq[0] += 1
        tp = tip + seq[0] * 1000
        t = {"chainId": 8453, "from": acc.address, "to": acc.address, "value": 0, "gas": 21000, "nonce": nonce,
             "maxPriorityFeePerGas": tp, "maxFeePerGas": vt.max_fee_wei(base, tp), "type": 2}
        return acc.sign_transaction(t).raw_transaction

    def ub(k=60):
        return int(w.eth.block_number) + k

    def wait_past(u):
        while int(w.eth.block_number) <= u + 3:
            time.sleep(0.5)

    n0 = int(w.eth.get_transaction_count(acc.address, "latest"))
    print(f"полоса {acc.address} nonce {n0}")
    res = {}
    # 1+2: ложная голова (Morpho ложно) n0; хвост n0+1 с истинными условиями
    u1 = ub()
    ok1, r1 = vt.send(tx(n0), [p_false_m, vt.pred_block("<=", u1)])
    ok2, r2 = vt.send(tx(n0 + 1), [p_true_m, p_true_a, vt.pred_block("<=", u1)])
    print(f"T1 ложное Morpho, nonce {n0}: принято={ok1} {r1[:90]}")
    print(f"T2 истинные Morpho+агрегатор за ложной головой, nonce {n0 + 1}: принято={ok2} {r2[:90]}")
    wait_past(u1)
    n1 = int(w.eth.get_transaction_count(acc.address, "latest"))
    res["T1_not_included"] = ok1 and n1 == n0
    res["T2_blocked_by_head"] = ok2 and n1 == n0
    print(f"после срока ub={u1}: nonce на цепи {n1} (ожидание {n0})")
    # 3: AND Morpho + агрегатор, оба истинны
    u3 = ub()
    ok3, r3 = vt.send(tx(n0), [p_true_m, p_true_a, vt.pred_block("<=", u3)])
    print(f"T3 истинные Morpho+агрегатор, nonce {n0}: принято={ok3} {r3[:90]}")
    t0 = time.time()
    while time.time() - t0 < 14 and int(w.eth.get_transaction_count(acc.address, "latest")) == n0:
        time.sleep(0.3)
    n3 = int(w.eth.get_transaction_count(acc.address, "latest"))
    res["T3_included"] = ok3 and n3 == n0 + 1
    if ok3 and n3 == n0 + 1:
        rc = w.eth.get_transaction_receipt(r3)
        print(f"   включена: блок {rc['blockNumber']} idx {rc['transactionIndex']} газ {rc['gasUsed']} "
              f"за {time.time() - t0:.1f} с")
    # 4: разлок истинно, Morpho ложно
    u4 = ub()
    ok4, r4 = vt.send(tx(n3), [p_true_a, p_false_m, vt.pred_block("<=", u4)])
    print(f"T4 агрегатор истинно + Morpho ложно, nonce {n3}: принято={ok4} {r4[:90]}")
    wait_past(u4)
    n4 = int(w.eth.get_transaction_count(acc.address, "latest"))
    res["T4_not_included"] = ok4 and n4 == n3
    print(f"итог nonce {n4}; {res}")
    print("VTS2 ПРОБА: " + ("✅ всё как ожидалось" if all(res.values()) else "🔴 расхождение"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
