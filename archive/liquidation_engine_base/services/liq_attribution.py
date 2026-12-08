"""LTG (06.11): кто взял позицию и почему мы — нет. Холодный путь (пуши TG, строки журнала), не hot path.

Владелец: «по удачным — "Ликвидация исполнена"; где не взяли — явно: Atlas или конкурент вне Atlas, с чёткой
причиной». Источник правды — цепь: событие `Liquidate` Morpho Blue по заёмщику (топик 3) → tx → `to` (Atlas
EntryPoint = Atlas), `from`, позиция в блоке, tip. Сбой RPC → «не установлено», не догадка.
"""
from __future__ import annotations

import threading

import requests

import config

_T_MORPHO_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
_session = requests.Session()
_tx_cache: dict = {}
_lock = threading.Lock()

# trigger_reason → путь, как в MORPHO_PATHS / MOONWELL_PATHS
PATH_LABEL = {
    "svr_unlock": "путь 1 · по разлоку Atlas",
    "svr_shot": "путь 1 · N* по cutoff",
    "svr_transmit": "путь 2 · transmit OCR2",
    "morpho_oracle": "путь 4 · реактивный (оракул)",
    "morpho_sweeper": "путь 5 · подметальщик",
    "v6_vt": "путь 6 · пачка V6 за metacall (validity tx)",
    "v6_nstar": "путь 6 · пачка V6 в N* (validity tx)",
    "v6_vt_p4": "путь 6 · пачка V6 за metacall, страж цепочки P4 (validity tx)",
    "v6_race": "путь 6 · пачка V6, гонка после разлока",
    "v6_vt_safe": "путь 6 · одиночка за VTS2 (провал Atlas, validity tx)",
    "vt2": "путь 2 · стоящая validity tx за transmit",
    "mw_ocr2": "Moonwell 1 · OCR2",
    "mw_paid": "Moonwell 2 · платный разлок",
    "mw_dual": "Moonwell 3 · Dual",
    "mw_paid_dual": "Moonwell 4 · платный Dual",
    "mw_reactive": "Moonwell 5 · реактивный",
    "mw_early": "Moonwell 6 · ранний разлок",
    "mw_rest": "Moonwell 7 · добор остатка",
    "mw_gov": "Moonwell 8 · governance",
    "mw_vt": "Moonwell 2 · цепочка validity tx за transmit",
    "mw_cv": "Moonwell 9 · validity tx за пополнением кэша (MCV)",
}


def path_label(trigger: str) -> str:
    t = (trigger or "").strip()
    return PATH_LABEL.get(t, t or "путь не указан")


def _url() -> str:
    return str(getattr(config, "RPC_PUBLICNODE", "") or config.RPC_NATIVE)


def _rpc(method: str, params: list):
    r = _session.post(_url(), json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=8).json()
    if "error" in r:
        raise RuntimeError(str(r["error"])[:120])
    return r.get("result")


def _atlas_addrs() -> set:
    out = {str(getattr(config, "ATLAS_ENTRYPOINT_BASE", "") or "").lower()}
    return {a for a in out if a}


def tx_info(tx_hash: str) -> dict | None:
    """{from, to, idx, block, tip_gwei, atlas} или None (сбой RPC)."""
    h = (tx_hash or "").lower()
    if not h:
        return None
    with _lock:
        if h in _tx_cache:
            return _tx_cache[h]
    try:
        t = _rpc("eth_getTransactionByHash", [h])
    except Exception:
        return None
    if not t:
        return None
    tip = int(t.get("maxPriorityFeePerGas") or t.get("gasPrice") or "0x0", 16) / 1e9
    info = {"from": (t.get("from") or "").lower(), "to": (t.get("to") or "").lower(),
            "idx": int(t.get("transactionIndex") or "0x0", 16), "block": int(t.get("blockNumber") or "0x0", 16),
            "tip_gwei": tip, "hash": h}
    info["atlas"] = info["to"] in _atlas_addrs()
    with _lock:
        if len(_tx_cache) > 2000:
            _tx_cache.clear()
        _tx_cache[h] = info
    return info


def morpho_takers(borrowers: list, from_block: int, to_block: int) -> dict | None:
    """borrower(lower) → {liquidator, tx, block, idx, atlas, tip_gwei} по событиям Liquidate Morpho Blue.
    None — сбой RPC (не путать с «никто не взял» = {})."""
    blue = str(getattr(config, "MORPHO_BLUE_ADDRESS", "") or "")
    bs = [b.lower() for b in borrowers if b]
    if not blue or not bs:
        return {}
    out: dict = {}
    try:
        for i in range(0, len(bs), 40):
            topics = ["0x" + b[2:].zfill(64) for b in bs[i:i + 40]]
            logs = _rpc("eth_getLogs", [{"address": blue, "fromBlock": hex(max(0, int(from_block))),
                                         "toBlock": hex(int(to_block)),
                                         "topics": [_T_MORPHO_LIQ, None, None, topics]}]) or []
            for lg in logs:
                b = "0x" + lg["topics"][3][-40:]
                caller = "0x" + lg["topics"][2][-40:]
                if b in out:
                    continue
                info = tx_info(lg["transactionHash"]) or {}
                out[b] = {"liquidator": caller, "tx": lg["transactionHash"], "block": int(lg["blockNumber"], 16),
                          "idx": int(lg["transactionIndex"], 16), "atlas": bool(info.get("atlas")),
                          "tip_gwei": info.get("tip_gwei"), "sender": info.get("from", "")}
    except Exception:
        return None
    return out


def who(t: dict) -> str:
    if t.get("atlas"):
        return f"Atlas (tx разлока, idx {t.get('idx')})"
    tip = t.get("tip_gwei")
    tip_s = f", tip {tip:.2f} gwei" if isinstance(tip, (int, float)) else ""
    return f"конкурент вне Atlas {str(t.get('sender') or t.get('liquidator') or '?')[:10]} (idx {t.get('idx')}{tip_s})"


def takers_lines(takers: dict, our_block: int | None = None, our_idx: int | None = None,
                 our_tip: float | None = None) -> list:
    """Сгруппировать взявших: Atlas одной строкой, каждый конкурент — своей; где стоял он относительно нас."""
    groups: dict = {}
    for t in takers.values():
        k = "atlas" if t.get("atlas") else (t.get("sender") or t.get("liquidator") or "?")
        g = groups.setdefault(k, {"n": 0, "t": t})
        g["n"] += 1
    lines = []
    for k, g in sorted(groups.items(), key=lambda kv: (kv[0] != "atlas", -kv[1]["n"])):
        t = g["t"]
        rel = ""
        if our_block and t.get("block"):
            if t["block"] < our_block:
                rel = f" — на {our_block - t['block']} блок(а) раньше нас"
            elif t["block"] == our_block and our_idx is not None:
                rel = f" — в нашем блоке перед нами (наш idx {our_idx})" if t["idx"] < our_idx else " — после нас"
            if (not t.get("atlas") and our_tip is not None and isinstance(t.get("tip_gwei"), (int, float))
                    and t["block"] == our_block):
                rel += f"; его tip {t['tip_gwei']:.2f} > нашего {our_tip:.2f}" if t["tip_gwei"] > our_tip else ""
        lines.append(f"• {who(t)}: {g['n']} поз.{rel}")
    return lines


def explain_single(category: str, reason: str, comp: dict | None) -> str:
    """Понятная причина ревёрта одиночного выстрела (receipt_collector)."""
    c = (category or "").split()[0]
    if comp and comp.get("liquidator"):
        info = comp.get("info") or {}
        t = {"atlas": info.get("atlas"), "idx": info.get("idx"), "tip_gwei": info.get("tip_gwei"),
             "sender": info.get("from"), "liquidator": comp.get("liquidator")}
        bd = comp.get("block_diff")
        when = (f"на {bd} блок(а) раньше нас" if isinstance(bd, int) and bd > 0
                else "в нашем блоке перед нами" if bd == 0 else "")
        base = f"позицию взял {who(t)}" + (f" — {when}" if when else "")
        if t["atlas"]:
            return base + ". Atlas ликвидирует в своей tx разлока — это место недостижимо"
        return base + ". Проиграли конкуренту вне Atlas" + (" по tip/месту в блоке" if bd == 0 else " по скорости")
    if c == "competitor":
        return "позицию уже ликвидировали до нас (кто — по цепи не найдено)"
    if c == "not_liquidatable":
        return ("позиция здорова в момент исполнения: цена раунда ещё не применена или HF восстановился; "
                "чужой ликвидации не найдено — ошибка модели/времени")
    if c == "swap_unprofitable":
        return "продажа залога не окупила долг (своп ниже minProfit)"
    if c == "pool_no_liquidity":
        return "в пуле продажи залога нет ликвидности"
    if c == "rpc_error":
        return "причина не установлена: реплей ревёрта недоступен (сбой RPC)"
    return f"ошибка исполнения контракта: {(reason or c)[:120]}"
