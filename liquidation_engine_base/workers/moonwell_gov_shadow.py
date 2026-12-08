"""MW-GOV-SHADOW (27.10.2026): тень пути 8 — исполнение governance Moonwell + ликвидации, без выстрела и без деплоя.

Владелец 27.10: кошелёк до 0.03 ETH не пополнять (ставка головы блока ETA ≈ 2.6 gwei × 8M газа) — выстрела нет.
Тень проверяет весь путь движка на живом событии:
  • VAA — из calldata tx очереди (релейер 0xa000881b → 0x84eAF5e8): ABI-bytes с заголовком VAA (версия 1, подписи),
    чья полезная нагрузка несёт calldata вызовов из QueuedTransaction;
  • жертвы — moonwell_gov.assess (книга с новыми CF/ценами);
  • вердикт — MoonwellLiquidatorV2.simulateAfterProposal(VAA, checks) через eth_call: код V2 подставлен по адресу
    зонда (state override, abi/MoonwellLiquidatorV2.runtime.json), время блока = ETA (blockOverrides). Контракт сам
    исполняет предложение и считает precheck + размер по каждой жертве на состоянии ПОСЛЕ него;
  • момент: прогноз за REMIND (30 мин) и «would fire» в ETA − LEAD; итог исполнения сравнивает нас с победителем.
RPC: только eth_call / eth_getTransactionByHash — единицы вызовов на предложение.
"""
from __future__ import annotations

import json
import os
import time

import requests
from eth_abi import decode, encode
from eth_utils import keccak

import config

_ABI_PATH = os.path.join(os.path.dirname(__file__), "..", "abi", "MoonwellLiquidatorV2.runtime.json")
# Адреса зонда: код V2 подставляется сюда только внутри eth_call; в цепи по ним ничего нет.
PROBE = "0x00000000000000000000000000000000004d5767"
PROBE_OWNER = "0x00000000000000000000000000000000004d5701"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
WETH = "0x4200000000000000000000000000000000000006"
S_SIM = keccak(text="simulateAfterProposal(bytes,(address,address,address,uint256)[])")[:4]
REASONS = {0: "ok", 1: "healthy", 2: "no_debt", 3: "no_collateral", 4: "expired", 5: "no_cash", 6: "paused",
           7: "comptroller"}

_code: list = [None]          # собранный код V2 (bytes) или "" — самопроверка не прошла


def enabled() -> bool:
    return bool(getattr(config, "MOONWELL_GOV_SHADOW", True))


def _urls() -> list[str]:
    """Узлы, которые держат state override + blockOverrides (Infura — проверено BR6 05.10); по порядку."""
    names = ("RPC_INFURA", "RPC_DRPC_KEY", "RPC_WARM")
    out = [str(getattr(config, n, "") or "").strip().strip('"') for n in names]
    return [u for u in out if u.startswith("http")] + ["https://base.gateway.tenderly.co"]


def _rpc(method: str, params: list, timeout: float = 20.0, need=None):
    """Первый узел с ответом. Пустой ответ без ошибки (null; для getLogs — [], если need его не принимает) — отказ
    узла, а не ответ: 27.10 на проде eth_call вернул null, getLogs — [] при логах в блоке."""
    last = None
    for url in _urls():
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=timeout).json()
        except Exception as exc:                       # noqa: BLE001 — узел недоступен → следующий
            last = f"{type(exc).__name__}"
            continue
        if "error" in r:
            last = str(r["error"].get("message") if isinstance(r["error"], dict) else r["error"])[:120]
            continue
        res = r.get("result")
        if res is None or (need is not None and not need(res)):
            last = f"empty {method}"
            continue
        return res
    raise RuntimeError(f"no node: {last}")


# ── VAA ──────────────────────────────────────────────────────────────────────


def extract_vaa(calldata: bytes, datas: list[bytes]) -> bytes | None:
    """ABI-bytes в calldata tx очереди, который является VAA (версия 1, n подписей по 66 байт, тело ≥ 51 байт)
    и несёт calldata первого вызова предложения. Обход 32-байтных слов после селектора: слово = длина, дальше байты."""
    need = bytes(datas[0]) if datas else b""
    for off in range(4, len(calldata) - 32, 32):
        n = int.from_bytes(calldata[off:off + 32], "big")
        if n < 57 or off + 32 + n > len(calldata):
            continue
        blob = calldata[off + 32:off + 32 + n]
        sigs = blob[5]
        if blob[0] != 1 or not sigs or n < 6 + 66 * sigs + 51:
            continue
        if need and need not in blob[6 + 66 * sigs + 51:]:
            continue
        return bytes(blob)
    return None


def fetch_vaa(queue_tx: str, datas: list[bytes]) -> bytes | None:
    """VAA из calldata tx очереди (eth_getTransactionByHash) или None."""
    tx = _rpc("eth_getTransactionByHash", [queue_tx]) or {}
    raw = tx.get("input") or tx.get("data") or "0x"
    return extract_vaa(bytes.fromhex(raw[2:]), datas)


# ── код V2 под подменой ──────────────────────────────────────────────────────

def _immutables(owner: str) -> dict:
    from services.moonwell_book import COMPTROLLER
    from workers.moonwell_gov import GOVERNOR
    return {"MORPHO": MORPHO, "GOVERNOR": GOVERNOR, "COMPTROLLER": COMPTROLLER, "WETH": WETH, "owner": owner}


def runtime_code(owner: str = PROBE_OWNER) -> bytes:
    """deployedBytecode V2 с immutable, вписанными по смещениям (как конструктор)."""
    with open(_ABI_PATH) as f:
        art = json.load(f)
    code = bytearray.fromhex(art["object"][2:])
    vals = _immutables(owner)
    for name, refs in art["immutables"].items():
        word = bytes(12) + bytes.fromhex(vals[name][2:])
        for r in refs:
            code[r["start"]:r["start"] + r["length"]] = word
    return bytes(code)


def _override() -> dict:
    return {PROBE: {"code": "0x" + _code[0].hex()}}


def ready() -> bool:
    """Код собран и самопроверка геттерами под подменой прошла (один раз; сбой узла — повторим позже)."""
    if _code[0] is not None:
        return bool(_code[0])
    try:
        code = runtime_code()
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV_SHADOW] off: code {type(exc).__name__}: {str(exc)[:120]}")
        _code[0] = b""
        return False
    want = _immutables(PROBE_OWNER)
    bad = []
    for name, val in want.items():
        try:
            r = _rpc("eth_call", [{"to": PROBE, "data": "0x" + keccak(text=f"{name}()")[:4].hex()}, "latest",
                                  {PROBE: {"code": "0x" + code.hex()}}])
        except Exception as exc:                      # noqa: BLE001 — узлы недоступны: не вердикт, повторим
            print(f"[MW_GOV_SHADOW] self-check deferred: {str(exc)[:120]}")
            return False
        if "0x" + r[-40:].lower() != val.lower():
            bad.append(name)
    _code[0] = b"" if bad else code
    print(f"[MW_GOV_SHADOW] self-check {'FAILED ' + ','.join(bad) + ' → тень выключена' if bad else 'ok'}"
          f" ({len(code)} байт)")
    return not bad


# ── симуляция ────────────────────────────────────────────────────────────────

def eta_block(eta: int) -> tuple[int, int]:
    """Первый блок Base с timestamp ≥ eta: (номер, время). До Denim — 2 с от генезиса, после — 200 мс
    (services/base_time, С4b)."""
    from services import base_time
    n = base_time.first_block_at(eta)
    return n, base_time.ts(n)


def simulate(vaa: bytes, checks: list[tuple], *, number: int, ts: int, block="latest") -> dict:
    """simulateAfterProposal на состоянии `block` с блоком (number, ts). checks: (mLoan, mColl, borrower, repay|0).
    → {"executed", "rows": [{"reason", "repay", "seize", "redeem"}…]} в порядке checks."""
    data = S_SIM + encode(["bytes", "(address,address,address,uint256)[]"],
                          [vaa, [(ml, mc, b, int(r)) for ml, mc, b, r in checks]])
    tx = {"from": PROBE_OWNER, "to": PROBE, "data": "0x" + data.hex(), "gas": hex(30_000_000)}
    blk = hex(block) if isinstance(block, int) else block
    r = _rpc("eth_call", [tx, blk, _override(), {"number": hex(number), "time": hex(ts)}], timeout=30.0)
    executed, reasons, repays, seizes, redeems = decode(
        ["bool", "uint8[]", "uint256[]", "uint256[]", "uint256[]"], bytes.fromhex(r[2:]))
    rows = [{"reason": REASONS.get(int(x), str(x)), "repay": int(a), "seize": int(s), "redeem": int(d)}
            for x, a, s, d in zip(reasons, repays, seizes, redeems)]
    return {"executed": bool(executed), "rows": rows}


# ── прогон по предложению ────────────────────────────────────────────────────

def ensure_vaa(p: dict) -> bytes | None:
    """VAA предложения: из p["vaa"] или из tx очереди (p["key"]) → p["vaa"] (pending переживает рестарт)."""
    if p.get("vaa"):
        return bytes.fromhex(p["vaa"][2:])
    datas = [bytes.fromhex(k.split(":", 1)[1][2:]) for k in p.get("call_keys") or []]
    vaa = fetch_vaa(p["key"], datas)
    if vaa:
        p["vaa"] = "0x" + vaa.hex()
    else:
        print(f"[MW_GOV_SHADOW] VAA не найден в tx {p['key'][:12]}")
    return vaa


def run(p: dict, victims: list[dict], *, block="latest") -> dict | None:
    """Вердикт V2 по жертвам assess (ml/mc/a/px_l/px_c) на блоке ETA. None — тень выключена или нет VAA."""
    if not enabled() or not ready():
        return None
    vaa = ensure_vaa(p)
    if not vaa:
        return None
    from analysis.moonwell_hf import usd
    n, ts = eta_block(int(p["eta"]))
    res = simulate(vaa, [(v["ml"], v["mc"], v["a"], 0) for v in victims], number=n, ts=ts, block=block)
    ok, prem, why = [], 0.0, {}
    for v, r in zip(victims, res["rows"]):
        if r["reason"] == "ok":
            ok.append(v["a"])
            prem += max(0.0, usd(r["redeem"], v["px_c"]) - usd(r["repay"], v["px_l"]))
        else:
            why[r["reason"]] = why.get(r["reason"], 0) + 1
    return {"n": n, "ts": ts, "executed": res["executed"], "ok": ok, "total": len(victims), "prem": prem,
            "why": why}


def line(r: dict | None) -> str:
    if not r:
        return ""
    why = ", ".join(f"{k}×{v}" for k, v in sorted(r["why"].items()))
    return (f"Тень V2 (блок {r['n']}): исполнение {'✓' if r['executed'] else '✗ — VAA не проходит'}, "
            f"к выстрелу {len(r['ok'])}/{r['total']}, премия ≈ ${r['prem']:,.0f}" + (f" ({why})" if why else ""))


def verdict(r: dict, e: dict, liqs: list[dict]) -> str:
    """Итог исполнения: наш выстрел (would fire) против победителя. liqs — ликвидации блока исполнения."""
    taken = {str(x.get("borrower") or "").lower() for x in liqs if x.get("block") == e["block"]}
    ours = {a.lower() for a in r["ok"]}
    lag = e["block"] - r["n"]
    return (f"Тень: would fire блок {r['n']} (t_send {r.get('t_send', 0):+.1f} с), победитель {e['block']}#{e['idx']}"
            f" ({'+' if lag >= 0 else ''}{lag} бл.); наших OK {len(ours)}, взято в блоке {len(taken)}, "
            f"совпало {len(ours & taken)}" + (f", взяли не из нашего списка {len(taken - ours)}"
                                               if taken - ours else ""))
