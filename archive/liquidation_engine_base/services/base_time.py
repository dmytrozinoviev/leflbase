"""Время блока Base по номеру — без RPC, до и после Denim (С4b, 31.10).

До Denim: ts(n) = genesis + 2·n (сверено с цепью много раз). Denim включается по времени блока
(`timestamp ≥ DENIM_ACTIVATION_TS`): первый блок Denim — следующий за последним 2-секундным, дальше
шаг ровно 200 мс по `timestampMs`, а `block.timestamp` — секунды (5 блоков на одну секунду).
Sepolia 21.10 (реплей С4b): 48418655 → …598, 48418656 → 600.000, 48418657 → 600.200, …

Номер первого блока Denim точный: все блоки до него — на старой формуле, это первый n с
genesis + 2·n ≥ метки. Неизвестно заранее только его `timestampMs`: на mainnet блоки идут по нечётным
секундам, а метка чётная (…599 → …601.000 или …600.x). По умолчанию — «родитель + 2 с»
(как на Sepolia); подтверждённый Denim ставит якорь по цепи — `observe_head` (С4d).

Cutoff SVR сравнивается с `block.timestamp` (секунды): N* = первый блок с ts > ts(ev) + cutoff —
после Denim это первый блок следующей секунды, а не «ev + cutoff/2 + 1».

С4d (01.11): Denim — по факту цепи, не по часам. Метка `DENIM_ACTIVATION_TS` наступит и при переносе хардфорка,
поэтому состояние решают соседние заголовки (`observe_head`, из denim_feed):
  planned   — до решения: формула по плану (как С4b), потребители «по стенным часам» — по-старому;
  confirmed — шаг к предыдущему заголовку < 2 с. Первый блок Denim решается из любого заголовка эпохи Denim
              (`_solve`: до него genesis + 2n, после — шаг 200 мс), а не «первый увиденный»: рестарт 06.11
              застаёт Denim посреди, и блоки до подписки обязаны остаться на 200 мс. Номер и timestampMs —
              из цепи, даже если Denim пришёл не на плановом блоке;
  postponed — два шага подряд по 2 с, оба с ts ≥ метки (у первого блока Denim шаг тоже 2 с — одного мало):
              старая формула для всех n. Из postponed в confirmed — можно (Denim позже).
"""
from __future__ import annotations

import math
import threading

import config

_lock = threading.Lock()
_anchor: dict = {}          # {"n": первый блок Denim, "ms": его timestampMs} — только после confirmed
_st: dict = {"state": "planned", "prev": None, "late2": 0, "bad": False}  # prev = (n, ms); late2 — 2-с шагов после метки
_NEVER = 10 ** 15           # postponed: «первый блок Denim» за горизонтом — старая формула везде


def _g() -> int:
    return int(getattr(config, "BASE_GENESIS_TS", 1686789347))


def _bt() -> int:
    return int(getattr(config, "BASE_BLOCK_TIME_SEC", 2))


def _act() -> int:
    return int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))


def _step_ms() -> int:
    return int(getattr(config, "BASE_DENIM_BLOCK_MS", 200))


def _d() -> tuple[int, int]:
    """(номер, timestampMs) первого блока Denim. Конфиг читается каждый раз — тесты/смоук меняют
    генезис и метку; после confirmed — якорь из цепи."""
    state = _st["state"]
    if state == "confirmed" and _anchor:
        return _anchor["n"], _anchor["ms"]
    if state == "postponed":
        return _NEVER, (_g() + _bt() * _NEVER) * 1000
    return _d_plan()


def _d_plan() -> tuple[int, int]:
    g, bt = _g(), _bt()
    n = max(0, math.ceil((_act() - g) / bt))
    return n, (g + bt * n) * 1000


def denim_block() -> int:
    return _d()[0]


def ts_ms(n: int) -> int:
    """timestampMs блока n."""
    n = int(n)
    nd, md = _d()
    if n < nd:
        return (_g() + _bt() * n) * 1000
    return md + _step_ms() * (n - nd)


def ts(n: int) -> int:
    """block.timestamp блока n (секунды)."""
    return ts_ms(n) // 1000


def t(n: int) -> float:
    """Время блока n для таймеров (секунды с дробью): до Denim = ts(n)."""
    return ts_ms(n) / 1000.0


def step_sec(n: int) -> float:
    """Длина блока n (от предыдущего)."""
    return _step_ms() / 1000.0 if int(n) > denim_block() else float(_bt())


def step_at(now: float) -> float:
    """Длина блока в момент `now` — для печати «≈ B+k»."""
    state = _st["state"]
    if state == "planned":
        return _step_ms() / 1000.0 if now >= _act() else float(_bt())
    return _step_ms() / 1000.0 if state == "confirmed" else float(_bt())


def scale_blocks(n: int, at_block: int | None = None) -> int:
    """DN (04.11): окно, заданное в 2-с блоках (конфиги до Denim: «30 блоков» = 60 с), → столько же секунд в
    блоках эпохи `at_block` (None — по состоянию цепи). После Denim ×10: иначе окна молча сжимаются до 6 с."""
    n = int(n)
    on = denim_on() if at_block is None else int(at_block) >= denim_block()
    if not on or n <= 0:
        return n
    return int(n * _bt() * 1000 // _step_ms())


def first_block_at(ts_sec: float) -> int:
    """Первый блок с block.timestamp ≥ ts_sec."""
    nd, md = _d()
    g, bt = _g(), _bt()
    n = max(0, math.ceil((ts_sec - g) / bt))
    if n < nd:
        return n
    target = math.ceil(ts_sec) * 1000          # block.timestamp ≥ x ⇔ timestampMs ≥ ⌈x⌉·1000
    return nd + max(0, math.ceil((target - md) / _step_ms()))


def apply_block(ev_block: int, cutoff_sec: float) -> int:
    """N*: первый блок с ts > ts(ev_block) + cutoff (строгое `>`, замер 50717969 → 50717975)."""
    return first_block_at(math.floor(ts(ev_block) + float(cutoff_sec)) + 1)


def _solve(n: int, ms: int) -> tuple[int, int]:
    """Заголовок эпохи Denim (n, timestampMs) → (первый блок Denim, его timestampMs).

    ms(n) = ms(nd) + step·(n − nd), ms(nd) = (g + bt·(nd − 1))·1000 + s, переходный шаг s ∈ (0, bt·1000]
    ⇒ nd = ⌈(ms − step·n − 1000·g) / (bt·1000 − step)⌉. Вторая подходящая точка (nd + 1 при s > bt·1000 − step)
    даёт те же времена всех блоков, кроме nd (разница < step) — берём меньшую. Sepolia: 48418657 → 48418656."""
    g, bt_ms, st = _g(), _bt() * 1000, _step_ms()
    nd = -((-(ms - st * n - 1000 * g)) // (bt_ms - st))
    return nd, ms - st * (n - nd)


def _consistent(n: int, nd: int, md: int) -> bool:
    """Решение согласуется с цепью: nd не позже заголовка, переходный шаг в (0, bt]. Иначе — не тот генезис
    (смоук против другой цепи) или битый заголовок: якорь не трогаем."""
    s = md - (_g() + _bt() * (nd - 1)) * 1000
    return 0 < nd <= n and 0 < s <= _bt() * 1000


def denim_state() -> str:
    """planned | confirmed | postponed (С4d)."""
    return _st["state"]


def denim_on() -> bool:
    """Denim подтверждён цепью — потребители «после метки» (morpho_gate, denim_feed) смотрят сюда."""
    return _st["state"] == "confirmed"


def observe_head(n: int, ms: int, exact: bool = True) -> str | None:
    """Заголовок (номер, timestampMs; exact=False — только секунды ·1000) → новое состояние, если сменилось.

    Шаг считается только между соседними номерами: после пропуска решения нет до следующей пары. Повтор и
    откат номера (реорг, дубль второго источника) игнорируются. После confirmed каждый точный заголовок
    пересчитывает якорь (`_solve`) — подтверждение по секундам уточняется первым же timestampMs."""
    n, ms = int(n), int(ms)
    if n <= 0 or ms <= 0:
        return None
    bt_ms = _bt() * 1000
    changed = None
    with _lock:
        prev = _st["prev"]
        if prev is not None and n <= prev[0]:
            return None
        _st["prev"] = (n, ms)
        state = _st["state"]
        if prev is not None and n == prev[0] + 1:
            step = ms - prev[1]
            if state != "confirmed" and 0 <= step < bt_ms:
                _st["state"], _st["late2"] = "confirmed", 0
                changed = "confirmed"
            elif state == "planned" and step >= bt_ms and ms >= _act() * 1000:
                _st["late2"] += 1
                if _st["late2"] >= 2:
                    _st["state"] = "postponed"
                    changed = "postponed"
            elif state == "planned":
                _st["late2"] = 0
        # якорь — из каждого точного заголовка (без timestampMs — только при подтверждении, по секундам)
        if _st["state"] == "confirmed" and (exact or changed == "confirmed"):
            nd, md = _solve(n, ms)
            prev_a = dict(_anchor)
            if not _consistent(n, nd, md):
                if not _st.get("bad"):
                    _st["bad"] = True
                    print(f"[BASE_TIME] ⚠️ заголовок {n} timestampMs={ms} не согласуется с генезисом {_g()} "
                          f"(решение {nd}) — якорь {'по плану' if not prev_a else 'прежний'}")
                if not prev_a:
                    nd, md = _d_plan()
                    _anchor.update(n=nd, ms=md)
            elif prev_a.get("n") != nd or prev_a.get("ms") != md:
                _anchor.update(n=nd, ms=md)
                if prev_a and not changed:
                    print(f"[BASE_TIME] якорь Denim уточнён: блок {nd} timestampMs={md} (по заголовку {n}; "
                          f"было {prev_a['n']}/{prev_a['ms']})")
    if changed == "confirmed":
        print(f"[BASE_TIME] 🔴 Denim подтверждён цепью: первый блок {_anchor['n']} timestampMs={_anchor['ms']} "
              f"(шаг {ms - prev[1]} мс к блоку {n}; план {max(0, math.ceil((_act() - _g()) / _bt()))})")
    elif changed == "postponed":
        print(f"[BASE_TIME] ⚠️ метка {_act()} прошла, блоки 2 с ({n - 1}→{n}) — Denim НЕ наступил, старая формула")
    return changed


def reset() -> None:
    """Тесты."""
    with _lock:
        _anchor.clear()
        _st.update(state="planned", prev=None, late2=0, bad=False)
