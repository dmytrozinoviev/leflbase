"""MW-GOV-FIRE (27.10.2026): путь 8, вариант Б — боевой выстрел MoonwellLiquidatorV2.executeAndLiquidate в блок ETA.

Решение владельца 27.10: кошелёк не пополнять, ставка — максимум по балансу полосы (.claude/MOONWELL_PATHS.md).
  • За PREP_SEC до ETA: жертвы moonwell_gov.assess (книга с новыми CF/ценами) → пара и ноги продажи каждой
    (moonwell_shot.rank_pairs / best_plan — как у выстрелов V1/V3) → вердикт V2 через eth_call тени
    (simulateAfterProposal на блоке ETA; сбой узла — fail-open, контракт сам пропустит здоровых).
  • Пачка: по убыванию оценки в пределах GAS_CAP; tx = executeAndLiquidate(VAA, deadline, shots).
  • Полоса (GBL 20.11): взаймы на событие — самая богатая свободная из всех зарегистрированных (см. borrow_lane); maxFee = свободный баланс / лимит газа (clamp_fee_to_balance),
    tip не дороже COST_PCT оценки пачки; выстрел, чья оценка не окупает свой газ по этой цене, выпадает.
  • Отправка в ts(N_eta) + OFFSET_SEC (окно fb1 блока, как у OCR2) через moonwell_shot.fire_at (kill switch MW,
    DRY_RUN, опоздание → откат nonce).
  • MGT (09.11): выпавшие из головной пачки (газ по её ставке дороже оценки) — вторая tx «хвост» с той же полосы,
    nonce+1, tip MOONWELL_GOV_TAIL_TIP_GWEI, отправка через TAIL_DELAY_SEC после головной; VAA в ней тоже (исполнение
    мягкое — кто бы ни исполнил первым, хвост ликвидирует). 09.11: голова 3/24 $85, хвост ≈ $15–23 ушёл бэкранам.
Исход: встали раньше исполнителя — исполняем сами и берём всё; позже — GovernanceExecuted(false), ликвидации идут
бэкраном по тем, кого он не взял; сели на блок раньше — исполнение не проходит, все Skipped(HEALTHY) за газ проверок.
"""
from __future__ import annotations

import time

from eth_abi import encode
from eth_utils import keccak

import config
from analysis.moonwell_hf import usd

S_EXEC = keccak(text="executeAndLiquidate(bytes,uint256,(address,address,address,uint256,uint256,"
                     "(uint256,(uint8,address,address,bytes)[])[])[])")[:4]


def enabled() -> bool:
    return (bool(getattr(config, "MOONWELL_GOV_FIRE", False)) and bool(getattr(config, "MOONWELL_GOV_CONTRACT", ""))
            and config.moonwell_mode() == "live")


def encode_exec(vaa: bytes, deadline: int, shots: list[dict], markets: dict) -> bytes:
    from workers.moonwell_shot import encode_legs
    rows = [(s["pair"]["m_loan"], s["pair"]["m_coll"], s["borrower"], int(s["plan"]["repay"]), int(s["min_profit"]),
             encode_legs(s["plan"]["legs"], markets)) for s in shots]
    return S_EXEC + encode(["bytes", "uint256",
                            "(address,address,address,uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])[]"],
                           [vaa, int(deadline), rows])


def plan_shots(book, victims: list[dict], prices: dict, ts: int,
               detail: list | None = None) -> tuple[list[dict], dict]:
    """Жертвы → выстрелы с парой и ногами (лучшая пара по плану, запасные — R3). Без маршрута — в счётчик причин."""
    from workers import moonwell_shot as shot
    with book._lock:
        markets = dict(book.markets)
        accounts = dict(book.accounts)
        cf, li = int(book.close_factor or 0), int(book.liquidation_incentive or 0)
    out, why = [], {}
    for v in victims:
        acc = accounts.get(v["a"])
        if acc is None:
            continue
        pairs = shot.rank_pairs(acc, markets, close_factor=cf, liquidation_incentive=li, ts=ts, prices=prices)
        if not pairs:
            why["no_pair"] = why.get("no_pair", 0) + 1
            if detail is not None:
                detail.append((v["a"], "no_pair"))
            continue
        pl, pair, err = shot.best_plan(pairs[:3], markets)
        if pl is None:
            r = getattr(err, "reason", "no_route")
            why[r] = why.get(r, 0) + 1
            if detail is not None:
                detail.append((v["a"], r))
            continue
        mp = int(float(config.MOONWELL_MIN_PROFIT_ONCHAIN_USD) / (pair["p_loan"] / 1e36)) if pair["p_loan"] else 0
        out.append({"borrower": v["a"], "pair": pair, "plan": pl, "min_profit": mp})
    out.sort(key=lambda s: -s["plan"]["est_usd"])
    return out, why


def _verdicts(p: dict, shots: list[dict]) -> list[dict]:
    """Оставить выстрелы, которые V2 на блоке ETA назвал ok. Тень недоступна — все (fail-open)."""
    from workers import moonwell_gov_shadow as shadow
    if not shots or not shadow.ready() or not p.get("vaa"):
        return shots
    n, ts = shadow.eta_block(int(p["eta"]))
    try:
        res = shadow.simulate(bytes.fromhex(p["vaa"][2:]),
                              [(s["pair"]["m_loan"], s["pair"]["m_coll"], s["borrower"], 0) for s in shots],
                              number=n, ts=ts)
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV_FIRE] verdict skipped: {type(exc).__name__}: {str(exc)[:120]}")
        return shots
    if not res["executed"]:
        print("[MW_GOV_FIRE] verdict: VAA не исполняется на блоке ETA — пачка без фильтра")
        return shots
    return [s for s, r in zip(shots, res["rows"]) if r["reason"] == "ok"]


def _fees(gas_limit: int, free_wei: int, est_usd: float, eth_usd: float, tip_wei: int | None = None) -> dict | None:
    """Максимум по балансу полосы: maxFee = free/gas, tip ≤ COST_PCT·оценки/газ (хвост MGT — фиксированный tip_wei).
    None — баланс не тянет минимум."""
    from cache.gas_cache import clamp_fee_to_balance
    cap = None
    pct = float(getattr(config, "MOONWELL_GOV_FIRE_COST_PCT", 0.5))
    if tip_wei is not None:
        cap = max(1, int(tip_wei))
    elif eth_usd > 0 and est_usd > 0 and pct > 0:
        cap = max(1, int(est_usd * pct / eth_usd * 1e18 / gas_limit))
    huge = 10 ** 13
    f = clamp_fee_to_balance({"maxFeePerGas": huge, "maxPriorityFeePerGas": huge}, gas_limit, free_wei,
                             tip_cap_wei=cap)
    return None if f["maxFeePerGas"] >= huge else {**f, "type": 2}


def _pack(shots: list[dict], free_wei: int, eth_usd: float,
          tip_wei: int | None = None) -> tuple[list[dict], int, dict | None]:
    """В пределах GAS_CAP по убыванию оценки; затем выбросить выстрелы, чей газ по цене ставки дороже оценки."""
    from cache.gas_cache import get_base_fee_wei
    exec_gas = int(getattr(config, "MOONWELL_GOV_FIRE_EXEC_GAS", 1_500_000))
    cap = int(getattr(config, "MOONWELL_GOV_FIRE_GAS_CAP", 16_000_000))
    margin = float(getattr(config, "MOONWELL_GOV_FIRE_GAS_MARGIN", 1.2))
    base = int(get_base_fee_wei() or getattr(config, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9)))
    pack = list(shots)
    for _ in range(3):
        sel, gas = [], exec_gas
        for s in pack:
            if (gas + s["plan"]["gas"]) * margin <= cap:
                sel.append(s)
                gas += s["plan"]["gas"]
        if not sel:
            return [], 0, None
        limit = int(gas * margin)
        fees = _fees(limit, free_wei, sum(s["plan"]["est_usd"] for s in sel), eth_usd, tip_wei)
        if fees is None:
            return sel, limit, None
        price = base + int(fees["maxPriorityFeePerGas"])
        keep = [s for s in sel if s["plan"]["est_usd"] >= s["plan"]["gas"] * price * eth_usd / 1e18]
        if len(keep) == len(sel):
            return sel, limit, fees
        pack = keep
    return [], 0, None


def fire(book, p: dict, victims: list[dict], prices: dict) -> dict | None:
    """Подготовить, подписать и поставить выстрел к ts(N_eta) + OFFSET. Возвращает запись выстрела или None."""
    from web3 import Web3

    from cache import operator_pool as _op_pool
    from workers import moonwell_gov_shadow as shadow
    from workers import moonwell_shot as shot
    from workers import sniper_broadcast as _sb
    import asyncio
    t0 = time.time()
    tag = f"tx={p['key'][:12]}"
    vaa = shadow.ensure_vaa(p)
    if not vaa:
        print(f"[MW_GOV_FIRE] skip {tag}: нет VAA")
        return None
    n_eta, ts_eta = shadow.eta_block(int(p["eta"]))
    detail: list = []
    shots, why = plan_shots(book, victims, prices, ts_eta, detail)
    if detail:
        print(f"[MW_GOV_FIRE] без плана {tag}: " + ", ".join(f"{a[:10]}={r}" for a, r in detail))
    planned = len(shots)
    shots = _verdicts(p, shots)
    if not shots:
        print(f"[MW_GOV_FIRE] skip {tag}: выстрелов 0 (жертв {len(victims)}, план {planned}, причины {why})")
        return None
    if _sb._hot_loop is None:
        print(f"[MW_GOV_FIRE] skip {tag}: broadcast loop не поднят")
        return None
    with book._lock:
        markets = dict(book.markets)
    eth_usd = shot._eth_usd(markets)
    who = None
    if borrow_enabled():                              # GBL: полоса взаймы (занята за LEAD до ETA или сейчас)
        op = borrowed_account(p)
        if op is None:
            op, _ = borrow_lane(p, ts_eta)
        if op is None:
            print(f"[MW_GOV_FIRE] skip {tag}: нет свободной полосы")
            return None
        who = BORROW_WHO
        lanes = [op]
    else:
        lanes = shot._lanes()
    if not lanes:
        print(f"[MW_GOV_FIRE] skip {tag}: нет полос")
        return None
    frees = [(int(_op_pool.get_balance_wei(op.address) or 0) - shot._committed_wei(op.address), op) for op in lanes]
    free, op = max(frees, key=lambda x: x[0])
    sel, limit, fees = _pack(shots, free, eth_usd)
    if not sel or fees is None:
        print(f"[MW_GOV_FIRE] skip {tag}: баланс полосы {free / 1e18:.5f} ETH не тянет пачку "
              f"(выстрелов {len(shots)}, лимит {limit})")
        release_lane(p, "не тянет пачку")
        return None
    deadline = ts_eta + int(getattr(config, "MOONWELL_GOV_FIRE_DEADLINE_SEC", 4))
    calldata = encode_exec(vaa, deadline, sel, markets)
    nonce = _alloc(op, who)
    if nonce < 0:
        print(f"[MW_GOV_FIRE] skip {tag}: нет nonce {op.address[:10]}")
        release_lane(p, "нет nonce")
        return None
    try:
        tx = {"to": Web3.to_checksum_address(config.MOONWELL_GOV_CONTRACT), "data": calldata, "gas": limit,
              "nonce": nonce, "chainId": config.CHAIN_ID, **fees}
        raw = bytes(op.sign_transaction(tx).raw_transaction)
    except Exception as exc:                          # noqa: BLE001
        _op_pool.reset_nonce_for(op, nonce)
        print(f"[MW_GOV_FIRE] sign error {tag}: {type(exc).__name__}: {str(exc)[:120]}")
        release_lane(p, "ошибка подписи")
        return None
    top = sel[0]
    est = sum(s["plan"]["est_usd"] for s in sel)
    from services import base_time as _bt                                       # С4b
    _off = ("MOONWELL_GOV_FIRE_OFFSET_DENIM_SEC", -0.28) if n_eta >= _bt.denim_block() else \
        ("MOONWELL_GOV_FIRE_OFFSET_SEC", -2.0)
    t_send = ts_eta + float(getattr(config, *_off))
    e = {"kind": "gov", "borrower": top["borrower"], "pair": top["pair"],
         "plan": {**top["plan"], "est_usd": est}, "operator": op, "nonce": nonce, "raw_tx": raw,
         "tx_hash": "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"), "t_send": t_send,
         "t_signed": time.time(), "t_armed": t0, "tip_wei": int(fees["maxPriorityFeePerGas"]), "gas": limit,
         "cost_wei": limit * int(fees["maxFeePerGas"]), "status": "signed", "n_target": n_eta,
         "round": f"gov:{p['key'][:12]}", "hf": 0.0, "liq_bonus": 0.07,
         "shots": [s["borrower"] for s in sel]}
    e["group"] = [e]
    with shot._lock:
        shot._stats["signed"] += 1
        shot._remember(e)
    print(f"[MW_GOV_FIRE] signed N_eta={n_eta} {tag} shots={len(sel)}/{len(shots)} est=${est:,.2f} gas={limit} "
          f"tip={fees['maxPriorityFeePerGas'] / 1e9:.4f}gwei maxFee={fees['maxFeePerGas'] / 1e9:.4f}gwei "
          f"cost≤{e['cost_wei'] / 1e18:.5f}ETH op={op.address[:10]} nonce={nonce} free={free / 1e18:.5f}ETH "
          f"prep={int((time.time() - t0) * 1000)}ms send_in={t_send - time.time():+.2f}s tx={e['tx_hash'][:14]} "
          f"why={why}")
    asyncio.run_coroutine_threadsafe(shot.fire_at(e), _sb._hot_loop)
    rest = [s for s in shots if all(s is not x for x in sel)]
    if rest:
        try:
            e["tail"] = _fire_tail(rest, vaa, ts_eta, n_eta, op, free - e["cost_wei"], eth_usd, markets, fees, e, p, tag)
        except Exception as exc:                      # noqa: BLE001 — хвост не должен ронять голову
            print(f"[MW_GOV_FIRE] tail error {tag}: {type(exc).__name__}: {str(exc)[:160]}")
    return e


# ── GBL (20.11): полоса «взаймы» на событие ──────────────────────────────────────────────────────────────────────
# Решение владельца 20.11: кошелёк под governance не держим (события редкие и мелкие). За BORROW_LEAD_SEC до ETA
# берём самую богатую свободную полосу из ВСЕХ зарегистрированных (оператор V2, на ней ничего не висит: счётчик в
# процессе = latest = pending цепи), до ETA + хвост + BORROW_HOLD_SEC её nonce выдаётся только пути 8 (остальным -1 →
# no_nonce), потом возвращается. Ручной scripts/mw_gov_lane.sh больше не нужен.

BORROW_WHO = "gov"
_S_OPERATORS = "0x13e7c9d8"                        # operators(address)
_is_op: dict[str, bool] = {}                       # адрес → оператор V2 (кэш на процесс; только положительные)


def _alloc(op, who: str | None = None) -> int:
    """Nonce полосы; занятая путём 8 полоса — от имени займа (иначе пул отдаст -1)."""
    from cache import operator_pool as _op_pool
    if who is None and _op_pool.borrowed_by(op.address) == BORROW_WHO:
        who = BORROW_WHO
    return _op_pool.allocate_nonce_for(op, who=who) if who else _op_pool.allocate_nonce_for(op)


def borrow_enabled() -> bool:
    return enabled() and bool(getattr(config, "MOONWELL_GOV_BORROW", True))


def _cold_rpc(method: str, params: list):
    """Холодное чтение: бесключевые узлы первыми (как validity_tx.chain_nonce), Tenderly — запасом."""
    import requests
    urls = [str(getattr(config, n, "") or "").strip().strip('"') for n in ("RPC_PUBLICNODE", "RPC_NATIVE")]
    last = None
    for u in [x for x in urls if x.startswith("http")] + ["https://base.gateway.tenderly.co"]:
        try:
            r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=4.0).json()
        except Exception as exc:                      # noqa: BLE001 — узел недоступен → следующий
            last = type(exc).__name__
            continue
        if r.get("result") is not None:
            return r["result"]
        last = str(r.get("error"))[:80]
    raise RuntimeError(f"no node: {last}")


def _v2_operator(addr: str) -> bool | None:
    a = addr.lower()
    if _is_op.get(a):
        return True
    try:
        r = _cold_rpc("eth_call", [{"to": config.MOONWELL_GOV_CONTRACT,
                                      "data": _S_OPERATORS + "0" * 24 + a[2:]}, "latest"])
    except Exception:                                 # noqa: BLE001 — сбой узла не вердикт
        return None
    ok = int(r, 16) == 1
    if ok:
        _is_op[a] = True
    return ok


def _chain_balance(addr: str) -> int | None:
    try:
        return int(_cold_rpc("eth_getBalance", [addr, "latest"]), 16)
    except Exception:                                 # noqa: BLE001
        return None


def _chain_nonces(addr: str) -> tuple[int | None, int | None]:
    from services import validity_tx as _vt
    from services.receipt_collector import chain_pending_nonce
    try:
        latest = _vt.chain_nonce(addr)
    except Exception:                                 # noqa: BLE001
        latest = None
    try:
        pend = chain_pending_nonce(addr)
    except Exception:                                 # noqa: BLE001
        pend = None
    return latest, pend


def _candidates() -> list[tuple[int, object, str]]:
    """Все зарегистрированные полосы: (баланс wei, acct, причина негодности | '') по убыванию баланса."""
    from cache import operator_pool as _op_pool
    min_wei = int(float(getattr(config, "MOONWELL_GOV_BORROW_MIN_ETH", 0.01)) * 1e18)
    out = []
    for acct in _op_pool.list_operators():
        a = acct.address
        isop = _v2_operator(a)
        bal = _chain_balance(a)
        if bal is not None:
            _op_pool.set_balance_wei(a, bal)
        why = ""
        if isop is None or bal is None:
            why = "узел не ответил"
        elif not isop:
            why = "не оператор V2"
        elif bal < min_wei:
            why = f"баланс {bal / 1e18:.4f} < {min_wei / 1e18:.3f}"
        out.append((bal or 0, acct, why))
    return sorted(out, key=lambda x: -x[0])


def _hold_until(ts_eta: int) -> float:
    tail = int(getattr(config, "MOONWELL_GOV_TAIL_DEADLINE_SEC", 20)) if bool(getattr(config, "MOONWELL_GOV_TAIL",
                                                                                         True)) else 0
    dl = int(getattr(config, "MOONWELL_GOV_FIRE_DEADLINE_SEC", 4))
    return ts_eta + max(tail, dl) + float(getattr(config, "MOONWELL_GOV_BORROW_HOLD_SEC", 10))


def borrow_lane(p: dict, ts_eta: int) -> tuple[object | None, list[str]]:
    """Занять самую богатую свободную полосу до _hold_until(ETA). (acct | None, строки отказов по полосам)."""
    from cache import operator_pool as _op_pool
    from workers.svr_shot import held_operator_addresses
    idle = float(getattr(config, "MOONWELL_GOV_BORROW_IDLE_SEC", 10))
    try:
        held = held_operator_addresses()
    except Exception:                                 # noqa: BLE001
        held = set()
    notes = []
    for bal, acct, why in _candidates():
        a = acct.address
        if not why and a.lower() in held:
            why = "держит выстрел SVR"
        if not why:
            latest, pend = _chain_nonces(a)
            if latest is None or pend is None:
                why = "nonce цепи не прочитан"
            elif latest != pend:
                why = f"стоящая tx (latest {latest} ≠ pending {pend})"
            else:
                why = _op_pool.try_borrow(a, BORROW_WHO, _hold_until(ts_eta), latest, idle)
        if not why:
            p["lane"] = a
            print(f"[MW_GOV_FIRE] borrow tx={p['key'][:12]} lane={a[:10]} bal={bal / 1e18:.4f}ETH "
                  f"до ETA+{_hold_until(ts_eta) - ts_eta:.0f}s; отказы: {'; '.join(notes) or '—'}")
            return acct, notes
        notes.append(f"{a[:10]} {bal / 1e18:.4f}: {why}")
    print(f"[MW_GOV_FIRE] borrow FAIL tx={p['key'][:12]}: {'; '.join(notes) or 'полос нет'}")
    return None, notes


def release_lane(p: dict, why: str) -> None:
    from cache import operator_pool as _op_pool
    a = p.get("lane")
    if not a:
        return
    d = _op_pool.end_borrow(a, BORROW_WHO)
    if d >= 0:
        print(f"[MW_GOV_FIRE] release lane={a[:10]} ({why}); отклонено выдач другим: {d}")


def borrowed_account(p: dict):
    """Занятая под p полоса, если займ ещё действует."""
    from cache import operator_pool as _op_pool
    a = p.get("lane")
    if not a or _op_pool.borrowed_by(a) != BORROW_WHO:
        return None
    return next((x for x in _op_pool.list_operators() if x.address.lower() == a.lower()), None)


def readiness_line() -> str:
    """Строка в пуши «🏛/⏰»: какая полоса взялась бы сейчас (без займа)."""
    if not borrow_enabled():
        return ""
    from cache import operator_pool as _op_pool
    lead = int(float(getattr(config, "MOONWELL_GOV_BORROW_LEAD_SEC", 45)))
    try:
        cands = _candidates()
    except Exception as exc:                          # noqa: BLE001
        return f"Полоса: проверка не удалась ({type(exc).__name__})"
    for bal, acct, why in cands:
        if why:
            continue
        a = acct.address
        latest, pend = _chain_nonces(a)
        cur = _op_pool.get_nonce_for_address(a)
        if latest is not None and latest == pend == cur:
            return f"Полоса: займём за {lead} с до ETA — сейчас свободна {a[:10]} ({bal / 1e18:.4f} ETH) ✅"
    bad = ", ".join(f"{acct.address[:8]} {why or 'занята'}" for _, acct, why in cands[:4])
    return f"🔴 Полоса: сейчас свободной нет ({bad}) — повторим за {lead} с до ETA"


def _shot_line(s: dict, price_wei: int, eth_usd: float) -> str:
    pr = s["pair"]
    need = s["plan"]["gas"] * price_wei * eth_usd / 1e18
    return (f"{s['borrower'][:10]} {pr.get('coll_sym', '?')}/{pr.get('loan_sym', '?')} est=${s['plan']['est_usd']:.2f} "
            f"gas={s['plan']['gas']} газ≈${need:.2f}")


def _fire_tail(rest: list[dict], vaa: bytes, ts_eta: int, n_eta: int, op, free_wei: int, eth_usd: float,
               markets: dict, head_fees: dict, head: dict, p: dict, tag: str) -> dict | None:
    """MGT: выпавшие из головной пачки — вторая tx с той же полосы (nonce+1) по низкому tip, после головной."""
    from web3 import Web3

    from cache import operator_pool as _op_pool
    from cache.gas_cache import get_base_fee_wei
    from workers import moonwell_shot as shot
    from workers import sniper_broadcast as _sb
    import asyncio
    head_price = int(get_base_fee_wei() or 0) + int(head_fees["maxPriorityFeePerGas"])
    for s in rest:
        print(f"[MW_GOV_FIRE] вне головы {tag}: {_shot_line(s, head_price, eth_usd)}")
    if not bool(getattr(config, "MOONWELL_GOV_TAIL", True)):
        return None
    tip = int(float(getattr(config, "MOONWELL_GOV_TAIL_TIP_GWEI", 0.3)) * 1e9)
    base = int(get_base_fee_wei() or getattr(config, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9)))
    min_usd = float(getattr(config, "MOONWELL_GOV_TAIL_MIN_USD", 0.5))
    ok = [s for s in rest if s["plan"]["est_usd"] >= max(min_usd, s["plan"]["gas"] * (base + tip) * eth_usd / 1e18)]
    if not ok:
        print(f"[MW_GOV_FIRE] tail skip {tag}: не окупаются и по {tip / 1e9:.3f} gwei ({len(rest)} вне головы)")
        return None
    sel, limit, fees = _pack(ok, free_wei, eth_usd, tip_wei=tip)
    if not sel or fees is None:
        print(f"[MW_GOV_FIRE] tail skip {tag}: баланс {free_wei / 1e18:.5f} ETH после головы не тянет хвост "
              f"({len(ok)} выстрелов, лимит {limit})")
        return None
    deadline = ts_eta + int(getattr(config, "MOONWELL_GOV_TAIL_DEADLINE_SEC", 20))
    calldata = encode_exec(vaa, deadline, sel, markets)
    nonce = _alloc(op)
    if nonce != head["nonce"] + 1:
        if nonce >= 0:
            _op_pool.reset_nonce_for(op, nonce)
        print(f"[MW_GOV_FIRE] tail skip {tag}: nonce {nonce} ≠ голова+1 ({head['nonce'] + 1})")
        return None
    try:
        tx = {"to": Web3.to_checksum_address(config.MOONWELL_GOV_CONTRACT), "data": calldata, "gas": limit,
              "nonce": nonce, "chainId": config.CHAIN_ID, **fees}
        raw = bytes(op.sign_transaction(tx).raw_transaction)
    except Exception as exc:                          # noqa: BLE001
        _op_pool.reset_nonce_for(op, nonce)
        print(f"[MW_GOV_FIRE] tail sign error {tag}: {type(exc).__name__}: {str(exc)[:120]}")
        return None
    top = sel[0]
    est = sum(s["plan"]["est_usd"] for s in sel)
    e = {**{k: head[k] for k in ("kind", "t_armed", "n_target", "hf", "liq_bonus")},
         "borrower": top["borrower"], "pair": top["pair"], "plan": {**top["plan"], "est_usd": est},
         "operator": op, "nonce": nonce, "raw_tx": raw,
         "tx_hash": "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"),
         "t_send": head["t_send"] + float(getattr(config, "MOONWELL_GOV_TAIL_DELAY_SEC", 0.15)),
         "t_signed": time.time(), "tip_wei": int(fees["maxPriorityFeePerGas"]), "gas": limit,
         "cost_wei": limit * int(fees["maxFeePerGas"]), "status": "signed",
         "round": f"gov_tail:{p['key'][:12]}", "shots": [s["borrower"] for s in sel]}
    e["group"] = [e]
    with shot._lock:
        shot._stats["signed"] += 1
        shot._remember(e)
    print(f"[MW_GOV_FIRE] tail signed {tag} shots={len(sel)}/{len(rest)} est=${est:,.2f} gas={limit} "
          f"tip={fees['maxPriorityFeePerGas'] / 1e9:.4f}gwei maxFee={fees['maxFeePerGas'] / 1e9:.4f}gwei "
          f"nonce={nonce} deadline=ETA+{deadline - ts_eta}s tx={e['tx_hash'][:14]}")
    asyncio.run_coroutine_threadsafe(shot.fire_at(e), _sb._hot_loop)
    return e
