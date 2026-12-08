"""MW-GOV-SHADOW приёмка реплеем (27.10): тень на прошлых исполнениях governance Moonwell.

Для блока очереди Q и блока исполнения E: VAA из tx очереди, жертвы = LiquidateBorrow победителя в блоке E,
simulateAfterProposal на состоянии E−1 с блоком (E, ts(E)). Ожидание: executed=true, ok у всех жертв победителя.
Архивное состояние — config.RPC_INFURA (первым в пуле тени).

    venv/bin/python scripts/mw_gov_shadow_replay.py            # 26.10 и 17.10
    venv/bin/python scripts/mw_gov_shadow_replay.py Q E
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from eth_abi import decode  # noqa: E402
from eth_utils import keccak  # noqa: E402

from workers import moonwell_gov as gov  # noqa: E402
from workers import moonwell_gov_shadow as sh  # noqa: E402

EVENTS = {"26.10": (53087835, 53131035), "17.10": (52692735, 52735935)}
EV_LIQ = "0x" + keccak(text="LiquidateBorrow(address,address,uint256,address,uint256)").hex()


def _logs(block: int, address=None, topic=None) -> list[dict]:
    f = {"fromBlock": hex(block), "toBlock": hex(block)}
    if address:
        f["address"] = address
    if topic:
        f["topics"] = [topic]
    return sh._rpc("eth_getLogs", [f], need=bool)          # [] без ошибки — узел не догрузил, следующий


def run(name: str, q: int, e: int) -> bool:
    ql = [x for x in _logs(q, gov.GOVERNOR, gov.EV_QUEUE)]
    assert ql, f"{name}: нет QueuedTransaction в {q}"
    qtx = ql[0]["transactionHash"]
    _r, targets, _v, datas = decode(["address", "address[]", "uint256[]", "bytes[]"], bytes.fromhex(ql[0]["data"][2:]))
    calls = gov.decode_calls(targets, datas)
    vaa = sh.fetch_vaa(qtx, list(datas))
    print(f"[{name}] очередь {q} tx {qtx[:12]} {gov.fn_summary(calls)}; VAA {len(vaa) if vaa else None} байт")
    if not vaa:
        return False
    ex = _logs(e, gov.GOVERNOR, gov.EV_EXEC)
    wtx = ex[0]["transactionHash"].lower() if ex else ""
    liqs = [x for x in _logs(e, topic=EV_LIQ) if x["transactionHash"].lower() == wtx]
    checks = []
    for x in liqs:
        _liq, b, repay, mc, _seize = decode(["address", "address", "uint256", "address", "uint256"],
                                            bytes.fromhex(x["data"][2:]))
        checks.append((x["address"], mc, b, 0))
    print(f"[{name}] исполнение {e} tx {wtx[:12]} #{int(ex[0]['transactionIndex'], 16) if ex else '?'}; "
          f"ликвидаций победителя в tx: {len(checks)}")
    n, ts = e, sh.eta_block(0)[1] - 2 * sh.eta_block(0)[0] + 2 * e
    assert sh.ready(), "self-check"
    res = sh.simulate(vaa, checks, number=n, ts=ts, block=e - 1)
    ok = sum(r["reason"] == "ok" for r in res["rows"])
    for (ml, mc, b, _), r in zip(checks, res["rows"]):
        print(f"   {b[:10]} {ml[:8]}→{mc[:8]} {r['reason']:<12} repay={r['repay']} redeem={r['redeem']}")
    # контроль: без VAA жертвы должны быть здоровы (иначе это не разлок governance)
    base = sh.simulate(b"", checks, number=n, ts=ts, block=e - 1)
    h = sum(r["reason"] == "healthy" for r in base["rows"])
    print(f"[{name}] executed={res['executed']} ok={ok}/{len(checks)}; без VAA healthy={h}/{len(checks)}")
    return res["executed"] and ok == len(checks) and len(checks) > 0


if __name__ == "__main__":
    ev = {"cli": (int(sys.argv[1]), int(sys.argv[2]))} if len(sys.argv) == 3 else EVENTS
    good = [run(k, *v) for k, v in ev.items()]
    print("ИТОГ:", "✅" if all(good) else "❌", good)
    sys.exit(0 if all(good) else 1)
