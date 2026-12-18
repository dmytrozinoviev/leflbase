"""Состояние движка для бота (17.12): движок раз в STATE_S пишет data/<движок>/state.json, наблюдатель (читатель TG)
строит по нему экраны. Один бот — один читатель getUpdates, поэтому живое состояние движка ходит файлом.

Здесь же — служебное движка, которое бот просит без RPC: флаг рестарта из TG (data/<движок>/RESTART: движок
выходит, systemd поднимает) и пуш 🌡 «зона» (`bot.zone`). Ничего из этого не шлёт tx и не трогает ставки."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from chain import rpc
from strategies.morpho_unlock import ROLE as M1_ROLE

STATE_S = 5.0
STALE_S = 30.0            # состояние старше — движок молчит (упал, завис, стоит на посеве)
ZONE_EVERY = 6            # зона — каждый 6-й снимок (30 с)
ZONE_QUIET_S = 10.0       # …и не раньше 10 с после раунда/разлока Dual (ревью 18.12)
ZONE_MAX_DEFER_S = 180.0  # …но отложенная дольше — считается всё равно, если раунда не было 1 с (пролив, стоящие tx)


def write(path: Path, d: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, default=str, separators=(",", ":")))
    os.replace(tmp, path)


def read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def engine_state(e) -> dict:
    """Снимок движка Morpho (`engines.morpho.MorphoEngine`) для экранов."""
    h = e.feed.head
    lane = []
    for key, st in e.lane.standing.items():
        m = st.plan.meta
        lane.append({"key": key, "wallet": st.wallet.name, "nonce": st.nonce, "ub": st.ub, "tip_gwei": round(st.tip / 1e9, 3),
                     "placed": st.placed_block, "rolls": st.rolls, "role": st.plan.role, "mode": m.get("mode"),
                     "klass": m.get("klass"), "market": m.get("market"), "borrower": m.get("borrower"),
                     "round": m.get("round"), "edge_eth": round(m.get("edge_wei", 0) / 1e18, 6), "hashes": st.hashes[-1:]})
    vb = [{"key": k, "until": ub, "lane": i} for k, (ub, i) in e.m1_vbusy.items()]
    mk = {mid: {"pair": f"{m.coll_sym}/{m.loan_sym}", "lltv": m.lltv / 1e18} for mid, m in e.morpho.markets.items()}
    return {
        "t": time.time(), "pid": os.getpid(), "started": e.t_start, "mode": e.cfg.mode, "virtual": e.m1_virtual,
        "head": h.n if h else None, "head_t": h.t_recv if h else None, "paused": e.control.paused(),
        "fleet": e.fleet.summary(), "m1_role": M1_ROLE, "noop": sorted(e.m1_noop), "lane": lane, "vbusy": vb,
        "shadow_lanes_eth": list(e.cfg.m1.shadow_lanes_eth), "quar": e.quar, "m1": e.m1.summary(),
        "sim": e.pre.stats if e.pre else None, "lane_stats": e.lane.summary(), "pools": e.pools.summary(e._stream_ok()),
        "markets": mk, "probe_gwei": (e.probe.threshold_wei or 0) / 1e9, "tip_floor_gwei": e.lane.tip_floor() / 1e9,
        "base_gwei": e.gas.base_wei / 1e9, "l1_eth": e.l1_wei / 1e18, "lite": e.cfg.m1.lite,
        "owner": (e.pre.owner if e.pre else "") or "", "eth_usd": e.eth_usd(), "rpc": rpc.totals(),
        "feed": e.feed.stats, "ws": e.feed.ws_state, "lag_ms": e.watchdog.peek_lag(), "zone": e.zone.last, "zone_at": e.zone_at,
        "book": {"markets": len(e.morpho.markets), "positions": len(e.morpho.pos), "ok_at": e.book_ok_at},
    }


async def engine_loop(e, path: Path, restart_flag: Path) -> None:
    """Движок: снимок для бота, флаг рестарта, зона. Сбой снимка — в журнал, задача живёт."""
    path.parent.mkdir(parents=True, exist_ok=True)
    restart_flag.unlink(missing_ok=True)                # флаг, оставшийся до старта, — не повод выйти снова
    told, n, zone_due = 0.0, 0, ZONE_EVERY
    day_file = path.parent / "rpc_day.json"
    rpc.day_load(day_file)                              # счёт ключей за сутки — с того, что было до рестарта
    while True:
        await asyncio.sleep(STATE_S)
        n += 1
        if n % 12 == 0:
            try:
                rpc.day_save(day_file)
            except OSError as ex:
                e.j("bot_state_error", err=f"rpc_day: {ex}"[:200])
        try:
            t0 = time.perf_counter()
            # зона — раз в 30 с: до 40 мс на стенде 17.12, цикл движка горячий; ревью 18.12 — не рядом с раундом и не
            # при стоящих tx (иначе может совпасть с transmit и задержать план); отложенная — на следующем снимке
            since_round = time.time() - e.m1_round_at
            late = time.time() - e.zone_at > ZONE_MAX_DEFER_S
            if n >= zone_due and ((not e.lane.standing and since_round > ZONE_QUIET_S) or (late and since_round > 1.0)):
                zone_due = n + ZONE_EVERY               # и при сбое зоны — следующая через 30 с, снимок пишется
                try:
                    e.zone.tick()
                    e.zone_at = time.time()
                except Exception as ex:                 # noqa: BLE001 — сбой зоны не глушит снимок движка для бота
                    e.j("bot_state_error", err=f"zone: {type(ex).__name__}: {ex}"[:200])
            st = engine_state(e)
            st["bot_ms"] = round((time.perf_counter() - t0) * 1000, 1)     # цена снимка и зоны в цикле движка
            write(path, st)
        except Exception as ex:                         # noqa: BLE001
            e.j("bot_state_error", err=f"{type(ex).__name__}: {ex}"[:200])
        try:
            if not restart_flag.exists():
                continue
            busy = len(e.lane.standing)
            if busy:                                    # стоящие tx: выход потерял бы их квитанции — ждём
                if time.time() - told > 60:
                    told = time.time()
                    e.j("restart_deferred", standing=busy)
                continue
            why = restart_flag.read_text()[:200]
            restart_flag.unlink(missing_ok=True)
        except OSError as ex:
            e.j("bot_state_error", err=f"флаг рестарта: {ex}"[:200])
            continue
        e.j("restart", by="tg", why=why)
        try:
            rpc.day_save(day_file)                      # счёт ключей за сутки — до выхода
        except OSError:
            pass
        e.journal.close()
        os._exit(0)                                     # systemd (Restart=always) поднимет через 10 с
