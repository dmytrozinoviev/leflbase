"""Telegram-команды солвера Atlas (ATLAS-SOLVER, 14.11.2026) — для бота le-base (tg/bot.py).

Солвер — отдельный процесс (сервис `atlas-solver`, scripts/atlas_solver_bot/bot.py). Он пишет своё состояние в
data/atlas_solver_state.json (журнал journal.py) — команды читают его; /bonds дополнительно читает бонды с цепи
(холодный путь, бесключевой RPC). Стоп/старт ставок — файл data/ATLAS_SOLVER_STOP (солвер проверяет его на каждой
ставке, рестарт не нужен).

  /solver       — режим, здоровье, бонды, сутки и всё время, последние раунды
  /bonds        — бонды подписантов с цепи: bonded / unbonding / ETH на кошельке, порог газа metacall, как вывести
  /solver_bids  — последние 15 раундов со ставкой и исход
  /solver_stop  — стоп ставок (файл), /solver_start — снять
"""
import json
import os
import subprocess
import time

import requests

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
STATE_P = os.path.join(ROOT, "data", "atlas_solver_state.json")
KILL_P = os.path.join(ROOT, "data", "ATLAS_SOLVER_STOP")
ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
RPCS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co")
NAMES = {"0xedbd00e5": "KEY_3", "0x1cd78507": "KEY_4", "0x1c137093": "KEY_1", "0x3f41272b": "KEY_2"}

OUTCOME = {"won": "✅ победа", "lost": "🥈 проиграли", "failed": "❌ откат", "not_settled": "⚪ не сыграл",
           "pending": "⏳ ждём"}


def _state() -> dict:
    try:
        return json.load(open(STATE_P))
    except Exception:
        return {}


def _name(a: str) -> str:
    return NAMES.get((a or "").lower()[:10], (a or "")[:10])


def _ago(t: float) -> str:
    if not t:
        return "—"
    d = time.time() - float(t)
    return f"{d:.0f} с" if d < 120 else (f"{d / 60:.0f} мин" if d < 7200 else f"{d / 3600:.1f} ч")


def _service() -> str:
    try:
        return subprocess.run(["systemctl", "is-active", "atlas-solver"], capture_output=True, text=True,
                              timeout=5).stdout.strip() or "?"
    except Exception:
        return "?"


def _mode_line(s: dict) -> str:
    svc = _service()
    cfg = s.get("cfg", {})
    if svc != "active":
        return f"🔴 сервис atlas-solver: {svc}"
    if os.path.exists(KILL_P):
        return "⏸ СТОП ставок (файл /solver_stop) — аукционы смотрим, не ставим"
    if not cfg.get("live"):
        return "🟡 DRY — смотрим и считаем, ставки не отправляем"
    if s.get("live_ok") is False:
        return "🛑 ставки ВЫКЛ: потеря бонда ≥ порога (снимет перезапуск сервиса)"
    return "🟢 LIVE — ставим"


def status_lines() -> list:
    """2–3 строки для /status."""
    s = _state()
    if not s:
        return ["Атлас-солвер: нет данных (сервис atlas-solver не запускался?)"]
    d = s.get("day", {})
    bonds = s.get("bonds", {})
    b = " · ".join(f"{_name(a)} {v.get('bonded', 0):.3f}" + (" ⚠️" if v.get("low") else "") for a, v in bonds.items())
    return [f"<b>Атлас-солвер</b>: {_mode_line(s)}",
            f"  сутки: аукционов {d.get('mapped', 0)}/{d.get('auctions', 0)}, с ёмкостью {d.get('with_cap', 0)}, "
            f"ставок {d.get('rounds_bid', 0)}, побед {d.get('wins', 0)}, профит ≈${d.get('profit_usd', 0):,.0f}"
            + (f" · откатов {d['fails']}" if d.get("fails") else ""),
            f"  бонд, ETH: {b or '—'} — /solver /bonds"]


def bonded_map() -> dict:
    """{addr_lower: bonded ETH} из состояния — для блока полос /status."""
    return {a.lower(): v.get("bonded", 0) for a, v in _state().get("bonds", {}).items()}


def cmd_solver(reply, chat_id: int):
    s = _state()
    if not s:
        reply(chat_id, "Атлас-солвер: нет файла состояния (data/atlas_solver_state.json). Сервис: " + _service())
        return
    cfg, h, d, t = s.get("cfg", {}), s.get("health", {}), s.get("day", {}), s.get("total", {})
    lines = ["<b>🎯 Атлас-солвер (Chainlink SVR, Base)</b>\n", _mode_line(s),
             f"Контракт <code>{cfg.get('contract') or '—'}</code> · owner <code>{(cfg.get('owner') or '')[:10]}</code>",
             f"Маржа {cfg.get('margin', 0):.1%} · мин. профит ${cfg.get('min_profit_usd', 0):.0f} · "
             f"стоп при потере бонда {cfg.get('max_bond_loss', 0)} ETH · рынков {len(cfg.get('markets', {}))}",
             f"Процесс: {_ago(s.get('started'))} · WS {'✅' if h.get('ws_connected') else '❌'} "
             f"(последний аукцион {_ago(h.get('last_ws_msg'))}) · оптимизатор {_ago(h.get('opt_t'))}",
             "Книга (позиции HF≤1.10): " + ", ".join(f"{k} {v}" for k, v in (h.get("book") or {}).items()), ""]
    bonds = s.get("bonds", {})
    if bonds:
        lines.append(f"<b>Бонды</b> (кэш {_ago(s.get('bonds_t'))}; старт {s.get('bond0') or 0:.4f}):")
        for a, v in bonds.items():
            lines.append(f"  {_name(a)} <code>{a[:10]}</code> бонд {v.get('bonded', 0):.4f}"
                         + (f" (вывод {v['unbonding']:.4f})" if v.get("unbonding") else "")
                         + f" · на кошельке {v.get('eth', 0):.4f}" + (" ⚠️ ниже газа metacall" if v.get("low") else ""))
        liab = next(iter(bonds.values())).get("liability_eth", 0)
        if liab:
            lines.append(f"  порог: бонд ≥ ≈{liab:.4f} ETH (газ metacall при победе), иначе заявки отбрасываются")
    lines.append("")
    for name, x in (("Сутки UTC", d), ("Всё время", t)):
        lines.append(f"<b>{name}</b>: аукционов {x.get('auctions', 0)} (наших рынков {x.get('mapped', 0)}), "
                     f"с ёмкостью {x.get('with_cap', 0)}, раундов со ставкой {x.get('rounds_bid', 0)} "
                     f"(заявок {x.get('bids', 0)})\n  побед {x.get('wins', 0)} · проигрышей {x.get('lost', 0)} · "
                     f"откатов {x.get('fails', 0)} · не сыграло {x.get('not_settled', 0)} · "
                     f"профит {x.get('profit_eth', 0):.4f} WETH ≈ ${x.get('profit_usd', 0):,.0f}")
    rounds = s.get("rounds", [])[-5:]
    if rounds:
        lines.append("\n<b>Последние раунды</b> (всё — /solver_bids):")
        for r in reversed(rounds):
            lines.append(_round_line(r))
    reply(chat_id, "\n".join(lines))


def _round_line(r: dict) -> str:
    tt = time.strftime("%d.%m %H:%M", time.gmtime(r.get("t", 0)))
    o = OUTCOME.get(r.get("outcome"), r.get("outcome"))
    extra = ""
    if r.get("outcome") == "lost" and r.get("winner_bid_eth"):
        extra = f" · победитель {r['winner_bid_eth']:.3f}"
    if r.get("outcome") == "won":
        extra = f" · получили {r.get('got_weth', 0):.4f} WETH"
    return (f"  {tt} {r.get('coll')} n={r.get('n')} ёмк. {r.get('cap_weth', 0):.3f} → ставка "
            f"{r.get('bid_eth', 0):.3f} ETH (ожид. ${r.get('exp_profit_usd', 0):,.0f}) {o}{extra}")


def cmd_solver_bids(reply, chat_id: int):
    rounds = _state().get("rounds", [])[-15:]
    if not rounds:
        reply(chat_id, "Атлас-солвер: ставок ещё не было (раунды со ставкой появятся в первом каскаде ликвидаций).")
        return
    reply(chat_id, "<b>Раунды со ставкой</b> (UTC, новые сверху):\n" + "\n".join(_round_line(r) for r in reversed(rounds)))


def _rpc(method, params):
    for u in RPCS:
        try:
            j = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=8).json()
            if "result" in j:
                return j["result"]
        except Exception:
            continue
    raise RuntimeError(method)


def _sel(sig: str) -> str:
    from eth_utils import keccak
    return "0x" + keccak(text=sig)[:4].hex()


def cmd_bonds(reply, chat_id: int):
    s = _state()
    signers = s.get("cfg", {}).get("signers") or list(s.get("bonds", {}).keys())
    if not signers:
        reply(chat_id, "Подписантов нет (солвер в DRY или не запускался).")
        return
    lines = ["<b>Бонды Atlas</b> (с цепи, сейчас)\n"]
    tot = 0.0
    try:
        for a in signers:
            pad = a[2:].lower().rjust(64, "0")
            b = int(_rpc("eth_call", [{"to": ATLAS, "data": _sel("balanceOfBonded(address)") + pad}, "latest"]), 16) / 1e18
            u = int(_rpc("eth_call", [{"to": ATLAS, "data": _sel("balanceOfUnbonding(address)") + pad}, "latest"]), 16) / 1e18
            done = int(_rpc("eth_call", [{"to": ATLAS, "data": _sel("unbondingCompleteBlock(address)") + pad}, "latest"]), 16)
            e = int(_rpc("eth_getBalance", [a, "latest"]), 16) / 1e18
            tot += b
            lines.append(f"{_name(a)} <code>{a}</code>\n  бонд <b>{b:.4f}</b> ETH"
                         + (f" · на выводе {u:.4f} (готов с блока {done})" if u else "")
                         + f" · на кошельке {e:.4f} ETH")
    except Exception as ex:
        lines.append(f"RPC недоступен: {ex}")
    liab = next(iter(s.get("bonds", {}).values()), {}).get("liability_eth", 0)
    lines.append(f"\nВсего в бонде: <b>{tot:.4f} ETH</b> (на старте {s.get('bond0') or 0:.4f})")
    if liab:
        lines.append(f"Порог на подписанта: ≈{liab:.4f} ETH — газ metacall при победе (8.5M × maxFee × 1.1); ниже — "
                     f"Atlas молча отбрасывает его заявки.")
    lines.append("\nБонд — наш: газ побед платится из выручки, излишек Atlas возвращает в бонд; бонд тратится только на "
                 "откаты наших заявок. Вывод: от подписанта Atlas.unbond(x) → 64 блока (~13 с) → redeem(x).")
    reply(chat_id, "\n".join(lines))


def cmd_solver_stop(reply, chat_id: int):
    os.makedirs(os.path.dirname(KILL_P), exist_ok=True)
    open(KILL_P, "w").write(time.strftime("%Y-%m-%d %H:%M:%S UTC by TG", time.gmtime()))
    reply(chat_id, "⏸ Атлас-солвер: ставки ОСТАНОВЛЕНЫ (файл data/ATLAS_SOLVER_STOP). Аукционы продолжаем смотреть и "
                   "считать. Снять — /solver_start")


def cmd_solver_start(reply, chat_id: int):
    if os.path.exists(KILL_P):
        os.remove(KILL_P)
        reply(chat_id, "▶️ Атлас-солвер: стоп-файл снят, ставки возобновлены. " + _mode_line(_state()))
    else:
        reply(chat_id, "Стоп-файла не было. " + _mode_line(_state()))
