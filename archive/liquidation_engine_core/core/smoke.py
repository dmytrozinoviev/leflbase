"""Дымовой старт S1 против живых узлов (не моки — feedback 13.10): python -m core.smoke --network gnosis

Проверяет методами самого пути (feedback «RPC проверять методами пути»), на каждом узле своего списка:
  1. chainId = сети, свежесть latest (read + pending + send);
  2. pending-блок с транзакциями (узлы rpc.pending — триггер S3);
  3. eth_call со state override (код-подмена) + blockOverrides.time — основа обнаружения S3 (read + pending);
  4. nonce оператора max(latest, pending), баланс;
  5. подпись type-2: бэкенд coincurve, p50 < 1 мс;
  6. fan-out sendRaw на rpc.send заведомо неисполнимой tx (nonce добытой tx → «nonce too low», или nonce 0 с пустым
     балансом → «insufficient funds»): путь отправки до каждого узла проверен, газ не тратится;
  7. журнал jsonl пишется и читается; 8. TG доставлен (IPv4).
Ключ: OPERATOR_KEY из .env, либо --keyfile/--key-var (файл KEY=…; ключ никуда не копируется), либо одноразовый.
Код выхода 0 — всё PASS.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from eth_account import Account

from core import config, journal, wallet
from core.codec import make_call_encoder
from core.rpc import NEG, OK, Pool
from core.sender import Sender
from core.tg import TG

_GET_USER = make_call_encoder("getUserAccountData(address)")
_RET42 = "0x602a60005260206000f3"                 # PUSH1 42 MSTORE RETURN 32 байта
# TIMESTAMP PUSH1 0 MSTORE RETURN 32 — отдаёт block.timestamp (проверка blockOverrides.time)
_RET_TS = "0x4260005260206000f3"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    return ok


def per_node(pool: Pool, fn) -> list[tuple[str, bool, str]]:
    out = []
    for n in pool.nodes:
        try:
            ok, d = fn(n)
        except Exception as e:                    # noqa: BLE001
            ok, d = False, f"{type(e).__name__}: {e}"[:160]
        out.append((n.host, ok, d))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--env", default=None, help="путь .env (по умолчанию ./.env)")
    ap.add_argument("--keyfile", default=None)
    ap.add_argument("--key-var", default="OPERATOR_KEY")
    ap.add_argument("--journal", default="data/smoke.jsonl")
    ap.add_argument("--no-tg", action="store_true")
    a = ap.parse_args(argv)

    net = config.load(a.network, a.env)
    print(f"сеть {net.name} chain {net.chain_id} mode={net.mode}  read={len(net.rpc_read)} "
          f"pending={len(net.rpc_pending)} send={len(net.rpc_send)}", flush=True)
    read, pend, send = (Pool(net.rpc_read, "read"), Pool(net.rpc_pending, "pending", timeout=2.0),
                        Pool(net.rpc_send, "send", timeout=2.0))

    # 1. chainId + свежесть по каждому узлу всех списков
    for pool in (read, pend, send):
        def _cid(n):
            r = n.call("eth_chainId", [])
            if r.status != OK:
                return False, r.error
            b = n.call("eth_getBlockByNumber", ["latest", False])
            if b.status != OK or not b.value:
                return False, f"latest: {b.error}"
            age = time.time() - int(b.value["timestamp"], 16)
            cid = int(r.value, 16)
            return cid == net.chain_id and age < 30, f"chain {cid} блок {int(b.value['number'], 16)} " \
                                                     f"возраст {age:.0f} с {r.ms:.0f} мс"
        for h, ok, d in per_node(pool, _cid):
            check(f"chainId+latest {pool.name}/{h}", ok, d)

    # 2. pending с транзакциями (триггер видит пул узла)
    def _pend(n):
        best = 0
        for _ in range(5):
            r = n.call("eth_getBlockByNumber", ["pending", True])
            if r.status == OK and r.value:
                best = max(best, len(r.value.get("transactions", [])))
                if best:
                    break
            time.sleep(1.0)
        return best > 0, f"tx в pending: {best}"
    for h, ok, d in per_node(pend, _pend):
        check(f"pending {h}", ok, d)

    # 3. eth_call со state override + blockOverrides.time
    probe = "0x000000000000000000000000000000000000c0de"
    def _ovr(n):
        r = n.call("eth_call", [{"to": probe, "data": "0x"}, "latest", {probe: {"code": _RET42}}])
        if r.status != OK or int(r.value, 16) != 42:
            return False, f"state override: {r.status} {r.error or r.value}"
        b = n.call("eth_getBlockByNumber", ["latest", False])
        ts = int(b.value["timestamp"], 16) + 5
        r2 = n.call("eth_call", [{"to": probe, "data": "0x"}, b.value["number"], {probe: {"code": _RET_TS}},
                                 {"time": hex(ts)}])
        if r2.status != OK or int(r2.value, 16) != ts:
            return False, f"blockOverrides.time: {r2.status} {r2.error or r2.value} ≠ {ts}"
        return True, f"override 42 ✓, time +5 ✓ ({r.ms:.0f}/{r2.ms:.0f} мс)"
    for pool in (read, pend):
        for h, ok, d in per_node(pool, _ovr):
            check(f"eth_call override {pool.name}/{h}", ok, d)
    r = read.eth_call(net.aave_pool, _GET_USER(net.aave_pool))   # реальный вызов пула Aave через пул узлов
    check("Aave getUserAccountData", r.ok and len(r.value) == 192, f"{r.status} {r.node} {r.ms:.0f} мс")

    # 4–5. оператор
    wallet_backend = wallet.ecdsa_backend()
    check("ECDSA backend", wallet_backend == "CoinCurveECCBackend", wallet_backend)
    key, src = net.operator_key, "OPERATOR_KEY"
    if a.keyfile:
        key, src = config.parse_env(Path(a.keyfile).expanduser().read_text()).get(a.key_var, ""), a.keyfile
    if not key:
        key, src = Account.create().key.hex(), "одноразовый"
    op = wallet.Operator(key, net.chain_id)
    seen = op.sync_nonce(read, send)
    bal = read.balance(op.address)
    n0 = op.peek_nonce()
    check("nonce оператора", len(seen) >= 2, f"{op.address} ({src}) nonce {n0} по {len(seen)} ответам, "
          f"баланс {bal.value / 1e18 if bal.ok else '?'} {net.native}")
    p50 = op.sign_bench(200)
    check("подпись p50 < 1 мс", p50 < 1.0, f"{p50:.3f} мс")

    # 6. fan-out sendRaw неисполнимой tx
    zero_bal = bal.ok and bal.value == 0
    # nonce УЖЕ ДОБЫТОЙ tx (min по latest − 1), не max(pending) − 1: тот может быть tx в полёте (ключ пробы G4 в работе)
    # и наша с двойным газом её бы заменила. Добытый → «nonce too low»; nonce 0 при пустом балансе → «insufficient funds».
    mined = min((v for k, v in seen.items() if k.endswith("/latest")), default=0)
    if mined or zero_bal:
        gp = read.call("eth_gasPrice", [])
        fee = int(gp.value, 16) * 2 if gp.ok else 3 * 10**9
        raw, h = op.sign(to=op.address, nonce=mined - 1 if mined else 0, gas=21000, max_fee=fee, max_prio=fee)
        rep = Sender(send).broadcast(raw)
        want = ("nonce", "insufficient")
        nodes_ok = [r for r in rep.results if r.status == NEG and any(w in r.error.lower() for w in want)]
        check("sendRaw fan-out (неисполнимая tx)", len(nodes_ok) == len(send.nodes),
              " | ".join(f"{r.node}: {r.status} {r.ms:.0f} мс {r.error[:60]}" for r in rep.results))
    else:
        check("sendRaw fan-out (неисполнимая tx)", True, "пропуск: nonce 0 и баланс > 0 — неисполнимую tx не построить")

    # 7. журнал
    jpath = Path(a.journal)
    j = journal.Journal(jpath)
    rec = j.write("smoke", network=net.name, operator=op.address, nonce=n0, sign_p50_ms=round(p50, 3))
    j.close()
    back = [x for x in journal.read(jpath, "smoke") if x["t"] == rec["t"]]
    check("журнал jsonl", len(back) == 1, str(jpath))

    # 8. TG
    passed = sum(ok for _, ok, _ in results)
    if a.no_tg:
        check("TG", True, "пропуск --no-tg")
    else:
        tg = TG(net.tg_token, net.tg_chat, tag=net.tag, server=net.server_name)
        ok, st, ms = tg.send_now(f"🧪 smoke S1: {passed}/{len(results)} PASS до TG, nonce {n0}, "
                                 f"подпись p50 {p50:.2f} мс")
        check("TG доставлен (IPv4)", ok, f"{st} {ms:.0f} мс")

    bad = [n for n, ok, _ in results if not ok]
    print(f"\nИТОГ: {len(results) - len(bad)}/{len(results)} PASS" + (f"; FAIL: {', '.join(bad)}" if bad else ""))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
