"""RPC_BUDGET (02.11): счётчик HTTP-вызовов по провайдерам/ключам + суточный потолок для ключей с квотой.

Зачем: Chainstack #1 и #2 выжгли месячную квоту за ~48 ч каждый (#2: 30.10 19:26 → 01.11 19:49 UTC,
≈17 вызовов/с в среднем), Infura #1 — суточную к 07:30 UTC; после смерти Chainstack кольца оракула
перекатились на Infura. Кто именно ест ключи — не видно: счётчика по провайдеру не было.

Что делает:
  • хук на requests.Session.request и aiohttp.ClientSession._request (web3 HTTPProvider/AsyncHTTPProvider,
    рассылка, ленты) — считает JSON-RPC вызовы (пачка = N вызовов) по метке ключа (cs#1/cs#2/inf#1…
    из config; прочие — по хосту), потоку и методу, плюс ответы 429/403/прочие не-2xx;
  • `[RPC_BUDGET]` раз в RPC_BUDGET_REPORT_SEC (первая — через RPC_BUDGET_FIRST_REPORT_SEC): за окно
    вызовы/с по меткам, топ потоков и методов у ключевых; за сутки UTC — сумма и потолок;
  • RPC_BUDGET_DAILY="cs#2=90000,inf#3=25000" — суточный потолок (UTC) по метке. После
    (100 − RPC_BUDGET_SEND_RESERVE_PCT)% потолка ключ отдаёт только eth_sendRawTransaction, на 100% — ничего:
    вызов падает ConnectionError ДО сети, пулы уводят его в охлаждение как обычный отказ узла.
    TG — на 80% и на потолке (раз в сутки на метку).

Не считает: WS (подписки — уведомления у Chainstack/Infura тоже в счёт квоты) и urllib (проверки CSK).
Ключи в журнал не пишутся — только метки.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, defaultdict

import config

_KEYED = (                       # (метка, имя в config) — порядок важен только для отчёта
    ("cs#1", "RPC_CHAINSTACK_1"), ("cs#2", "RPC_CHAINSTACK_2"),
    ("inf#1", "RPC_INFURA"), ("inf#2", "RPC_INFURA_2"), ("inf#3", "RPC_INFURA_3"),
    ("drpc#1", "RPC_DRPC_KEY"), ("drpc#2", "RPC_DRPC_KEY_2"),
)

_lock = threading.Lock()
_prefixes: list[tuple[str, str]] = []        # (url-префикс без «/», метка)
_label_cache: dict[str, str] = {}
_win_calls: Counter = Counter()              # метка → вызовы за окно
_win_err: dict[str, Counter] = defaultdict(Counter)   # метка → {429/403/xxx/exc/cap}
_win_thr: dict[str, Counter] = defaultdict(Counter)   # метка → поток → вызовы
_win_meth: dict[str, Counter] = defaultdict(Counter)  # метка → метод → вызовы
_day: Counter = Counter()                    # метка → вызовы за сутки UTC
_day_key = [""]
_warned: dict[str, int] = {}                 # метка → 80 / 100 — уже сообщили сегодня
_caps: dict[str, int] = {}
_st = {"win_t0": time.time(), "blocked": 0}
_installed = [False]
_started = [False]

_THR_TAIL = re.compile(r"[\d_\-]+$")
_METHOD_RE = re.compile(rb'"method"\s*:\s*"([A-Za-z0-9_]+)"')


class BudgetExceeded(Exception):
    pass


def _parse_caps(spec: str) -> dict[str, int]:
    out = {}
    for part in (spec or "").split(","):
        k, _, v = part.strip().partition("=")
        if k.strip() and v.strip():
            try:
                out[k.strip()] = int(float(v))
            except ValueError:
                print(f"[RPC_BUDGET] ⚠️ потолок «{part.strip()}» не разобран")
    return out


def _init_prefixes() -> None:
    seen = set()
    _prefixes.clear()
    for label, name in _KEYED:
        u = str(getattr(config, name, "") or "").strip().split()[0:1]
        u = u[0].rstrip("/") if u else ""
        if u and u not in seen:
            seen.add(u)
            _prefixes.append((u, label))
            # WS-вариант того же ключа (для единообразия, если когда-то пойдёт через HTTP-хук)
            if u.startswith("https://"):
                _prefixes.append(("wss://" + u[8:], label))


def label_of(url: str) -> str:
    lab = _label_cache.get(url)
    if lab is not None:
        return lab
    lab = ""
    for p, l in _prefixes:
        if url.startswith(p):
            lab = l
            break
    if not lab:
        lab = url.split("//")[-1].split("/")[0].split("?")[0].split("@")[-1] or "?"
    if len(_label_cache) < 2000:
        _label_cache[url] = lab
    return lab


def _calls_and_method(data, js) -> tuple[int, str]:
    """Сколько JSON-RPC вызовов в теле и метод первого (для пачки — «batch:<метод>»)."""
    try:
        if js is not None:
            if isinstance(js, list):
                m = js[0].get("method", "?") if js and isinstance(js[0], dict) else "?"
                return max(1, len(js)), f"batch:{m}"
            if isinstance(js, dict):
                return 1, str(js.get("method", "?"))
        if data is None:
            return 1, "?"
        b = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8", "ignore")
        n = b.count(b'"method"')
        mm = _METHOD_RE.search(b)
        m = mm.group(1).decode() if mm else "?"
        return max(1, n), (f"batch:{m}" if n > 1 else m)
    except Exception:
        return 1, "?"


def _roll_day(now: float) -> None:
    k = time.strftime("%Y-%m-%d", time.gmtime(now))
    if k != _day_key[0]:
        _day_key[0] = k
        _day.clear()
        _warned.clear()


def _tg(text: str) -> None:
    try:
        from tg import notifier
        notifier.send_direct(text)
    except Exception:
        pass


def admit(url: str, data=None, js=None) -> tuple[str, int, str]:
    """Учесть вызов. Поднимает BudgetExceeded, если у метки кончился суточный потолок."""
    lab = label_of(url)
    n, meth = _calls_and_method(data, js)
    now = time.time()
    msg = None
    with _lock:
        _roll_day(now)
        cap = _caps.get(lab)
        if cap:
            used = _day[lab]
            is_send = meth.endswith("eth_sendRawTransaction")
            soft = cap * (100.0 - float(getattr(config, "RPC_BUDGET_SEND_RESERVE_PCT", 20.0))) / 100.0
            if used + n > cap or (not is_send and used + n > soft):
                _win_err[lab]["cap"] += n
                _st["blocked"] += n
                if _warned.get(lab, 0) < 100:
                    _warned[lab] = 100
                    msg = (f"🔒 RPC_BUDGET: {lab} — суточный потолок {cap} (использовано {used}); "
                           f"до 00:00 UTC ключ закрыт" + (" (кроме отправки tx)" if used < cap else ""))
                    print(f"[RPC_BUDGET] cap {lab}: used={used} cap={cap} — закрыт до 00:00 UTC")
                blocked = True
            else:
                blocked = False
                if used + n >= 0.8 * cap and _warned.get(lab, 0) < 80:
                    _warned[lab] = 80
                    msg = f"⚠️ RPC_BUDGET: {lab} — 80% суточного потолка ({used + n}/{cap})"
                    print(f"[RPC_BUDGET] 80% {lab}: {used + n}/{cap}")
        else:
            blocked = False
        if not blocked:
            _day[lab] += n
            _win_calls[lab] += n
            thr = _THR_TAIL.sub("", threading.current_thread().name) or "?"
            _win_thr[lab][thr] += n
            _win_meth[lab][meth] += n
    if msg:
        _tg(msg)
    if blocked:
        # RBC (02.11): «quota limit» и «429» — чтобы потребители со своими классификаторами
        # (Moonwell _is_transport_error, rpc_protocol_pool/rpc_logs_pool on_*_429) считали это
        # выбранной квотой и уводили ключ в длинный кулдаун. Было: текст не совпадал ни с одним
        # маркером → тик Moonwell падал без ротации (02.11 10:05–, 1.5k tick error, курсор стоял).
        raise BudgetExceeded(f"RPC_BUDGET: daily cap {lab} (quota limit, 429)")
    return lab, n, meth


def usage(url: str) -> tuple[int, int]:
    """KT (02.11): (вызовов за сутки UTC, потолок или 0) по метке ключа — выбор запасного ключа
    по остатку (rpc_tiers.key_load). URL через CSK, как в is_closed."""
    if not url:
        return 0, 0
    try:
        from services import chainstack_failover as _csk
        url = _csk.rewrite(url)
    except Exception:
        pass
    lab = label_of(url)
    with _lock:
        _roll_day(time.time())
        return int(_day.get(lab, 0)), int(_caps.get(lab, 0) or 0)


def is_closed(url: str) -> bool:
    """RBC (02.11): ключ закрыт потолком для обычных вызовов (≥ мягкого порога) — до 00:00 UTC.
    Для пулов со своей ротацией (FLASHBLOCKS, oracle_logs/ORACLE_TX): не возвращаться на ключ
    каждые 0.5–15 с. URL пропускается через CSK — пулы держат URL #1, уходит он на #2."""
    if not _caps or not url:
        return False
    try:
        from services import chainstack_failover as _csk
        url = _csk.rewrite(url)
    except Exception:
        pass
    lab = label_of(url)
    cap = _caps.get(lab)
    if not cap:
        return False
    soft = cap * (100.0 - float(getattr(config, "RPC_BUDGET_SEND_RESERVE_PCT", 20.0))) / 100.0
    with _lock:
        _roll_day(time.time())
        return _day[lab] >= soft


def note_status(lab: str, status) -> None:
    if status is None:
        _win_err[lab]["exc"] += 1
        return
    try:
        s = int(status)
    except Exception:
        return
    if s >= 300:
        _win_err[lab][str(s) if s in (403, 429) else "xxx"] += 1


def _install_hooks() -> None:
    if _installed[0]:
        return
    _installed[0] = True
    import requests
    _orig_req = requests.Session.request

    def _req(self, method, url, *a, **kw):
        if not isinstance(url, str) or method.upper() != "POST":
            return _orig_req(self, method, url, *a, **kw)
        try:
            lab, _, _ = admit(url, kw.get("data"), kw.get("json"))
        except BudgetExceeded as e:
            raise requests.exceptions.ConnectionError(str(e))
        try:
            r = _orig_req(self, method, url, *a, **kw)
        except Exception:
            note_status(lab, None)
            raise
        note_status(lab, getattr(r, "status_code", None))
        return r

    requests.Session.request = _req
    try:
        import aiohttp
        _orig_aio = aiohttp.ClientSession._request

        async def _aio(self, method, str_or_url, *a, **kw):
            if str(method).upper() != "POST":
                return await _orig_aio(self, method, str_or_url, *a, **kw)
            try:
                lab, _, _ = admit(str(str_or_url), kw.get("data"), kw.get("json"))
            except BudgetExceeded as e:
                raise aiohttp.ClientConnectionError(str(e))
            try:
                r = await _orig_aio(self, method, str_or_url, *a, **kw)
            except Exception:
                note_status(lab, None)
                raise
            note_status(lab, getattr(r, "status", None))
            return r

        aiohttp.ClientSession._request = _aio
    except Exception as e:
        print(f"[RPC_BUDGET] aiohttp hook failed: {type(e).__name__}: {e}")


def _dump_matrix(m: dict) -> None:
    path = str(getattr(config, "RPC_BUDGET_MATRIX_FILE", "") or "")
    if not path:
        return
    try:
        import json
        with open(path, "a") as f:
            f.write(json.dumps(m, separators=(",", ":")) + "\n")
    except Exception as e:
        print(f"[RPC_BUDGET] matrix write error: {type(e).__name__}: {e}")


def report_line(now: float | None = None) -> str:
    now = now or time.time()
    keyed = {lab for lab, _ in _KEYED}
    with _lock:
        _roll_day(now)
        dt = max(1.0, now - _st["win_t0"])
        calls = dict(_win_calls)
        err = {k: dict(v) for k, v in _win_err.items()}
        thr = {k: v.most_common(4) for k, v in _win_thr.items() if k in keyed}
        meth = {k: v.most_common(3) for k, v in _win_meth.items() if k in keyed}
        # MAP (02.11): полная матрица метка → поток/метод за окно, ВСЕ узлы (не только ключи) —
        # карта RPC по данным: кто куда ходит, когда бесплатные в 429 и ротация уводит на ключи.
        matrix = {"t": round(now), "dt": round(now - _st["win_t0"], 1),
                  "calls": dict(_win_calls), "err": {k: dict(v) for k, v in _win_err.items()},
                  "thr": {k: dict(v) for k, v in _win_thr.items()},
                  "meth": {k: dict(v) for k, v in _win_meth.items()}}
        day = dict(_day)
        blocked = _st["blocked"]
        _win_calls.clear(); _win_err.clear(); _win_thr.clear(); _win_meth.clear()
        _st["win_t0"], _st["blocked"] = now, 0
    _dump_matrix(matrix)
    labs = sorted(set(calls) | set(err), key=lambda l: (l not in keyed, -calls.get(l, 0)))

    def _e(l):
        e = err.get(l) or {}
        return ("" if not e else " err[" + " ".join(f"{k}={v}" for k, v in sorted(e.items())) + "]")

    parts = []
    for l in labs:
        c = calls.get(l, 0)
        s = f"{l}={c}({c / dt:.2f}/s)"
        if l in keyed:
            cap = _caps.get(l)
            s += f" day={day.get(l, 0)}" + (f"/{cap}" if cap else "")
        parts.append(s + _e(l))
    top = []
    for l in [l for l in labs if l in thr]:
        top.append(f"{l}: " + ", ".join(f"{t}={n}" for t, n in thr[l])
                   + " | " + ", ".join(f"{m}={n}" for m, n in meth.get(l, [])))
    return (f"[RPC_BUDGET] {dt / 60:.0f}m: " + " ".join(parts) + (f" | blocked={blocked}" if blocked else "")
            + ("\n[RPC_BUDGET] top " + " ‖ ".join(top) if top else ""))


def _state_path() -> str:
    return str(getattr(config, "RPC_BUDGET_STATE_FILE", "data/rpc_budget_day.json"))


def _save() -> None:
    """Сутки переживают рестарт: иначе каждый рестарт обнулял бы потолок."""
    import json, os
    with _lock:
        snap = {"day": _day_key[0], "calls": dict(_day), "warned": dict(_warned)}
    p = _state_path()
    tmp = p + ".tmp"
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(tmp, "w") as fh:
        json.dump(snap, fh)
    os.replace(tmp, p)


def _load() -> None:
    import json
    try:
        with open(_state_path()) as fh:
            snap = json.load(fh)
    except Exception:
        return
    with _lock:
        if snap.get("day") == _day_key[0]:
            _day.update({k: int(v) for k, v in (snap.get("calls") or {}).items()})
            _warned.update({k: int(v) for k, v in (snap.get("warned") or {}).items()})
    print(f"[RPC_BUDGET] сутки {_day_key[0]} из файла: "
          + (" ".join(f"{k}={v}" for k, v in _day.items()) or "—"))


def _loop() -> None:
    first = float(getattr(config, "RPC_BUDGET_FIRST_REPORT_SEC", 600.0))
    every = float(getattr(config, "RPC_BUDGET_REPORT_SEC", 3600.0))
    t_next = time.time() + first
    while True:
        time.sleep(60.0)
        try:
            _save()
        except Exception as e:
            print(f"[RPC_BUDGET] save error: {type(e).__name__}: {e}")
        if time.time() >= t_next:
            t_next = time.time() + every
            try:
                print(report_line())
            except Exception as e:
                print(f"[RPC_BUDGET] report error: {type(e).__name__}: {e}")


def start() -> None:
    """Из main.py, один раз, ДО chainstack_failover.start() (его хук переписывает ключ → мы видим итоговый URL)."""
    if _started[0]:
        return
    if not getattr(config, "RPC_BUDGET_ENABLED", True):
        print("[RPC_BUDGET] off (RPC_BUDGET_ENABLED=0)")
        return
    _started[0] = True
    _init_prefixes()
    _caps.clear()
    _caps.update(_parse_caps(getattr(config, "RPC_BUDGET_DAILY", "")))
    _roll_day(time.time())
    _load()
    _install_hooks()
    threading.Thread(target=_loop, daemon=True, name="rpc_budget").start()
    print(f"[RPC_BUDGET] start: ключей {len({l for _, l in _prefixes})} "
          f"({' '.join(sorted({l for _, l in _prefixes}))}) потолки "
          f"{' '.join(f'{k}={v}' for k, v in _caps.items()) or '—'} "
          f"резерв отправки {getattr(config, 'RPC_BUDGET_SEND_RESERVE_PCT', 20.0)}%")
