"""Проверки перед деплоем и после него (S5a, 16.10.2026). Читает цепь, ничего не подписывает.

    python -m adapters.aave_v3.preflight g0                                  # G0 заново: OEV/SVR, ревизия, фиды, пулы
    python -m adapters.aave_v3.preflight setup --contract 0x… --operator 0x… # чего не хватает (строки TODO для deploy)
    python -m adapters.aave_v3.preflight code  --contract 0x…                # код в сети = артефакт ядра побайтно

`--rpc URL` — читать с одного узла (репетиция на anvil), иначе пул `rpc.read` сети.

G0 (14.10, README gnosis §8): все источники AaveOracle → `AccessControlledOCR2Aggregator`, ни DualAggregator (SVR),
ни OEV-обёртки. Губернанс Aave переводит рынки на SVR — тогда transmit к пулу видят только через аукцион Atlas, и
бэкран ядра теряет смысл (урок v3 Arbitrum 07.10). Поэтому g0 — FAIL при любом агрегаторе не «OCR2/OCR1» и при
резерве, источник которого не разворачивается до агрегатора (кроме фиксированной цены — GHO).

`setup` — источник правды для `deploy_gnosis.sh --configure`: печатает `TODO <функция> <аргументы>` на каждую
недостающую настройку; пусто = настроено (повторный --configure шлёт 0 tx). Цели белого списка — `shot.swap_targets`
(Curve и ERC4626 из [pools]; V3 контракт проверяет по колбэку, Balancer — по immutable), allowance — долг каждого
резерва → POOL (контракт выдал бы его сам в первом выстреле: +≈ 25k газа в самую дорогую tx).
"""
from __future__ import annotations

import argparse
import sys

from eth_abi import decode

from adapters.aave_v3 import liquidator as L
from adapters.aave_v3.shot import swap_targets
from core import config
from core.codec import make_call_encoder
from core.multicall import aggregate
from core.rpc import Pool
from triggers.chainlink_ocr.feeds import reserves, resolve

enc_type = make_call_encoder("typeAndVersion()")
enc_desc = make_call_encoder("description()")
enc_sym = make_call_encoder("symbol()")
enc_cfg = make_call_encoder("getConfiguration(address)")
enc_rev = make_call_encoder("POOL_REVISION()")
enc_premium = make_call_encoder("FLASHLOAN_PREMIUM_TOTAL()")
enc_source = make_call_encoder("getSourceOfAsset(address)")
enc_bal = make_call_encoder("balanceOf(address)")
enc_allow = make_call_encoder("allowance(address,address)")
enc_owner = make_call_encoder("owner()")
enc_ops = make_call_encoder("operators(address)")
enc_tgt = make_call_encoder("swapTargets(address)")
enc_pool = make_call_encoder("POOL()")
enc_bal_v = make_call_encoder("BALANCER()")
enc_morpho = make_call_encoder("MORPHO()")

OK_AGG = ("OCR2Aggregator", "OffchainAggregator")       # OCR2 / OCR1 Chainlink: transmit виден в pending
BAD_WORDS = ("Dual", "SVR", "OEV", "Atlas", "Api3", "Redstone", "Pyth")
POOL_REVISION = 11                                      # S2: e-mode 3.2+, формула HF ревизии 11 (hf.py)
ALLOW_MIN = 2 ** 255                                    # «бесконечный» allowance (max − израсходованное)


def _str(raw: bytes | None) -> str:
    try:
        return decode(["string"], raw)[0] if raw else ""
    except Exception:                                   # noqa: BLE001 — не строка: не тот контракт
        return ""


def _u(raw: bytes | None) -> int | None:
    return int.from_bytes(raw[:32], "big") if raw and len(raw) >= 32 else None


def _a(raw: bytes | None) -> str:
    return "0x" + raw[12:32].hex() if raw and len(raw) >= 32 else ""


def agg_ok(type_and_version: str) -> bool:
    """Агрегатор Chainlink OCR2 / OCR1 без признаков SVR / OEV (их transmit к пулу через аукцион, не в pending)."""
    t = type_and_version
    return any(k in t for k in OK_AGG) and not any(w.lower() in t.lower() for w in BAD_WORDS)


def pool_of(net: config.Net, rpc: str) -> Pool:
    return Pool([rpc], "preflight", timeout=30) if rpc else Pool(net.rpc_read, "read", timeout=15)


def g0(net: config.Net, rpc: Pool) -> int:
    fails = 0
    def line(ok: bool | None, msg: str):
        nonlocal fails
        fails += ok is False
        print(f"{'OK  ' if ok else 'INFO' if ok is None else 'FAIL'} {msg}")

    cid = rpc.chain_id().unwrap()
    blk = rpc.block_number().unwrap()
    line(cid == net.chain_id, f"chainId {cid} (ждём {net.chain_id}), блок {blk}")
    rev = _u(rpc.eth_call(net.aave_pool, enc_rev(), blk).unwrap())
    line(rev == POOL_REVISION, f"POOL_REVISION {rev} (ядро считает HF формулой ревизии {POOL_REVISION})")
    prem = _u(rpc.eth_call(net.aave_pool, enc_premium(), blk).unwrap())
    line(None, f"FLASHLOAN_PREMIUM_TOTAL {prem} bps/100")

    res = reserves(rpc, net.aave_pool, blk)
    known = {t.address.lower(): s for s, t in net.tokens.items()}
    syms = aggregate(rpc, net.multicall3, [(a, enc_sym()) for a in res], blk, parallel=False)
    srcs = aggregate(rpc, net.multicall3, [(net.aave_oracle, enc_source(a)) for a in res], blk, parallel=False)
    cfgs = aggregate(rpc, net.multicall3, [(net.aave_pool, enc_cfg(a)) for a in res], blk, parallel=False)
    aggs = resolve(rpc, net.multicall3, net.aave_oracle, res, blk)
    line(len(res) == 9, f"резервов {len(res)} (S2: 9, девятый GHO)")
    uniq = sorted({a for a in aggs.values() if a})
    info = aggregate(rpc, net.multicall3, [(a, c) for a in uniq for c in (enc_type(), enc_desc())], blk, parallel=False)
    tv = {a: (_str(info[2 * i]), _str(info[2 * i + 1])) for i, a in enumerate(uniq)}
    want = {a.lower() for a in net.feeds}
    for a, sym, src, cfg in zip(res, syms, srcs, cfgs):
        s = _str(sym) or known.get(a, "?")
        c = _u(cfg) or 0
        flags = ",".join(n for n, b in (("active", 56), ("frozen", 57), ("borrowing", 58), ("paused", 60))
                         if c >> b & 1)
        agg = aggs.get(a)
        if agg is None:
            # без Chainlink за источником: допустимо только для фиксированной цены (GHO) — OEV-обёртка тоже сюда
            src_tv = _str(rpc.eth_call(_a(src), enc_type(), blk).value) if _a(src) else ""
            fixed = s == "GHO"
            line(fixed, f"{s:7} источник {_a(src)} без агрегатора Chainlink "
                        f"({'фикс. цена — триггер не нужен' if fixed else 'НЕИЗВЕСТНЫЙ ИСТОЧНИК'}) {src_tv} [{flags}]")
            continue
        t, d = tv[agg]
        good = agg_ok(t)
        line(good, f"{s:7} источник {_a(src)} → агрегатор {agg} «{t}» {d}"
                   f"{'' if agg in want else '  ⚠ нет в [feeds] toml'} [{flags}]")
    stale = want - set(uniq)
    if stale:
        line(None, f"в [feeds] toml, но не у AaveOracle: {sorted(stale)} — триггер берёт набор с цепи (feeds.py)")

    # пулы выхода: код есть, ликвидность по обоим токенам ([pools] — граф маршрутов S4)
    calls, keys = [], []
    for p in net.pools.values():
        for sym in (p.a, p.b):
            calls.append((net.tokens[sym].address, enc_bal(p.address)))
            keys.append((p.name, sym))
    bals = aggregate(rpc, net.multicall3, calls, blk, parallel=False)
    liq: dict[str, list[str]] = {}
    for (name, sym), raw in zip(keys, bals):
        v = (_u(raw) or 0) / 10 ** net.tokens[sym].decimals
        liq.setdefault(name, []).append(f"{v:,.2f} {sym}")
    for name, p in net.pools.items():
        code = rpc.call("eth_getCode", [p.address, hex(blk)]).unwrap()
        line(len(code) > 2, f"пул {name:18} {p.kind:7} {p.address} код {len(code) // 2 - 1} Б · {' / '.join(liq[name])}")
    bc = rpc.call("eth_getCode", [net.balancer_vault, hex(blk)]).unwrap()
    line(len(bc) > 2, f"Balancer vault {net.balancer_vault} код {len(bc) // 2 - 1} Б (флеш WXDAI / GNO)")
    print(f"\nG0: {'PASS' if not fails else f'FAIL × {fails}'} на блоке {blk}")
    return fails


def setup_todo(net: config.Net, rpc: Pool, contract: str, operator: str, block="latest") -> list[str]:
    """Недостающие настройки контракта: строки 'setOperator <op>' / 'setSwapTarget <t>' / 'approveSpender <tok>'."""
    contract = L.cs(contract)
    tg = swap_targets(net)
    res = reserves(rpc, net.aave_pool, block)
    calls = ([(contract, enc_ops(operator))] + [(contract, enc_tgt(t)) for t in tg]
             + [(a, enc_allow(contract, net.aave_pool)) for a in res])
    out = aggregate(rpc, net.multicall3, calls, block, parallel=False)
    todo = []
    if _u(out[0]) != 1:
        todo.append(f"setOperator {L.cs(operator)}")
    todo += [f"setSwapTarget {L.cs(t)}" for t, r in zip(tg, out[1:1 + len(tg)]) if _u(r) != 1]
    todo += [f"approveSpender {L.cs(a)}" for a, r in zip(res, out[1 + len(tg):]) if (_u(r) or 0) < ALLOW_MIN]
    return todo


def code_check(net: config.Net, rpc: Pool, contract: str) -> tuple[bool, str]:
    """Код в сети = рантайм-код артефакта с immutables, прочитанными у самого контракта (owner, POOL, BALANCER, MORPHO)."""
    contract = L.cs(contract)
    code = rpc.call("eth_getCode", [contract, "latest"]).unwrap()
    if len(code) <= 2:
        return False, f"нет кода по {contract}"
    owner, pool, bal, mor = (_a(rpc.eth_call(contract, e(), "latest").unwrap())
                             for e in (enc_owner, enc_pool, enc_bal_v, enc_morpho))
    if pool.lower() != net.aave_pool.lower() or bal.lower() != net.balancer_vault.lower() or int(mor, 16) != 0:
        return False, f"immutables не сети: POOL {pool} BALANCER {bal} MORPHO {mor}"
    want = L.runtime_code(net.aave_pool, "", net.balancer_vault, L.cs(owner))
    if code.lower() != want.lower():
        a, b = bytes.fromhex(code[2:]), bytes.fromhex(want[2:])
        diff = [i for i in range(min(len(a), len(b))) if a[i] != b[i]][:10]
        return False, f"код ≠ артефакт: длина {len(a)} vs {len(b)}, первые расхождения {diff}"
    return True, f"код = артефакт побайтно ({len(code) // 2 - 1} Б), owner {L.cs(owner)}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["g0", "setup", "code"])
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--rpc", default="")
    ap.add_argument("--contract", default="")
    ap.add_argument("--operator", default="")
    a = ap.parse_args()
    net = config.load(a.network)
    rpc = pool_of(net, a.rpc)
    if a.cmd == "g0":
        sys.exit(1 if g0(net, rpc) else 0)
    if not a.contract:
        sys.exit("--contract обязателен")
    if a.cmd == "code":
        ok, msg = code_check(net, rpc, a.contract)
        print(("OK   " if ok else "FAIL ") + msg)
        sys.exit(0 if ok else 1)
    if not a.operator:
        sys.exit("--operator обязателен")
    for t in setup_todo(net, rpc, a.contract, a.operator):
        print("TODO", t)


if __name__ == "__main__":
    main()
