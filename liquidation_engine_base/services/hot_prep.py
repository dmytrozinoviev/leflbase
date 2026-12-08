"""HY (28.10): горячий loop уступает GIL, пока поток svr_transmit готовит выстрел по transmit (BR20b).

Повод — 28.10 14:18:41 cbETH/USDC 0x2EdDe100 (блок 53203888): кадр transmit idx 1 принят в 41.270,
подпись готова в 41.394 при `prep=94/5ms` — 89 мс поток ждал GIL. За 57 мс до того применился раунд
cbBTC, и hot loop перебирал 5124 кандидата (`_morpho_dispatch → try_execute → compute_live_hf_morpho`,
LOOP_STALL 266 мс). Отправка в 41.415 — после закрытия кадра 2, мы в кадре 4 (idx 127), победитель
0xd4174E37 — в кадре 3 (idx 118) с чаевыми НИЖЕ наших (0.0047 против 0.0056 gwei). С 26.10 по 286
transmit: у первой цели wall p50 19 / p90 272 мс при CPU p50 9 мс, ожидание > 30 мс — в 38%.

TP (15.10) откладывает пробуждение реактивного пути только по активу transmit; перебор, уже
идущий по ДРУГОМУ активу, он не останавливает. Здесь — окно: `enter()` на transmit (поток ленты),
`leave()` после подписи (поток svr_transmit). Пока окно открыто, переборы Morpho в hot loop
(`_morpho_dispatch`, `_morpho_preconf_fire`) перед очередным кандидатом ждут `asyncio.sleep` —
loop стоит в select без GIL, прочие корутины и отправка (seq_sender — свои потоки) идут. Окно не
дольше SVR_TRANSMIT_HOT_MAX_MS от последнего входа: зависшая подготовка снайпер не держит.
"""
from __future__ import annotations

import asyncio
import collections
import sys
import threading
import time

import config

_STEP_SEC = 0.002
# HY-BG (28.10): потоки самой подготовки выстрела — им ждать собственное окно нельзя (простой до кэпа)
_EXEMPT = ("svr_transmit", "svr_shadow_prep", "svr_shot", "svr_prep_io", "mw_shot", "seq_direct")
# Сэмплер держателей GIL в окне: верх стека «ждёт» → поток GIL не держит
_IDLE = frozenset({
    "select", "poll", "epoll", "wait", "sleep", "acquire", "_wait_for_tstate_lock", "get", "_worker",
    "recv", "recv_into", "readinto", "read", "accept", "_recv", "control", "_poll", "result",
})
_SRC_MARK = ("/workers/", "/services/", "/cache/", "/core/")
_SAMPLE_SEC = 0.003

_lock = threading.Lock()
_n = 0                    # открытых окон (раунды cbETH и AERO могут прийти в одном кадре)
_until = 0.0              # perf_counter конца окна; читается без замка (одно присваивание float)
_stats = {"windows": 0, "yields": 0, "yield_ms": 0.0, "capped": 0, "bg_yields": 0, "bg_yield_ms": 0.0}
_holders: collections.Counter = collections.Counter()   # держатели GIL в текущем окне (сэмплер)
_wake = threading.Event()
_sampler_started = False


def enabled() -> bool:
    return bool(getattr(config, "SVR_TRANSMIT_HOT_YIELD", True))


def enter() -> tuple | None:
    """Открыть окно. → метка для since() / leave(); None — флаг выключен."""
    global _n, _until
    if not enabled():
        return None
    cap = float(getattr(config, "SVR_TRANSMIT_HOT_MAX_MS", 150.0)) / 1000.0
    with _lock:
        if not _n:
            _holders.clear()
        _n += 1
        _until = max(_until, time.perf_counter() + cap)
        _stats["windows"] += 1
        tok = (_stats["yields"], _stats["yield_ms"])
    _start_sampler()
    _wake.set()
    return tok


def leave(tok: tuple | None) -> None:
    global _n, _until
    if tok is None:
        return
    with _lock:
        _n = max(0, _n - 1)
        if not _n:
            _until = 0.0


def active() -> bool:
    return _until > time.perf_counter()


async def yield_if_hot() -> None:
    """В hot loop перед очередным кандидатом перебора: окно открыто — ждать его закрытия (или кэпа)."""
    if _until <= time.perf_counter():
        return
    t0 = time.perf_counter()
    with _lock:                    # счёт — на входе: строка выстрела печатается до leave(), а уступка
        _stats["yields"] += 1      # кончается после него (14:44:11 — hy=0 при уступившем loop'е)
    while _until > time.perf_counter():
        await asyncio.sleep(_STEP_SEC)
    ms = (time.perf_counter() - t0) * 1000.0
    with _lock:
        _stats["yield_ms"] += ms
        if _n:                     # окно ещё открыто, а loop отпущен — сработал кэп
            _stats["capped"] += 1


def wait_if_hot(bg: bool = False) -> None:
    """То же для фонового потока (FT: перебор раунда Dual в svr_round; HY-BG: прогрев transmit, раунды MW) —
    ждать с time.sleep. В потоках самой подготовки (_EXEMPT) — сразу назад: своё окно не ждут."""
    if _until <= time.perf_counter():
        return
    if bg and not getattr(config, "SVR_TRANSMIT_HOT_BG", True):
        return
    if threading.current_thread().name.startswith(_EXEMPT):
        return
    if asyncio._get_running_loop() is not None:   # из корутины time.sleep встал бы весь loop
        return
    t0 = time.perf_counter()
    with _lock:
        _stats["yields"] += 1
        _stats["bg_yields"] += 1
    while _until > time.perf_counter():
        time.sleep(_STEP_SEC)
    ms = (time.perf_counter() - t0) * 1000.0
    with _lock:
        _stats["yield_ms"] += ms
        _stats["bg_yield_ms"] += ms


def _sig(name: str, frame) -> str:
    """«поток:функция[<наш кадр]» — номер воркера пула срезан (svr_warm_3 → svr_warm)."""
    base = name.rstrip("0123456789").rstrip("_-") or name
    inner = frame.f_code.co_name
    f, own = frame, ""
    for _ in range(12):
        if f is None:
            break
        fn = f.f_code.co_filename
        if any(m in fn for m in _SRC_MARK) and "/venv/" not in fn and "site-packages" not in fn:
            own = f"{fn.rsplit('/', 1)[-1][:-3]}.{f.f_code.co_name}"
            break
        f = f.f_back
    return f"{base}:{inner}" + (f"<{own}" if own and not own.endswith("." + inner) else "")


def _sampler() -> None:
    """HY-BG: пока окно открыто — раз в 3 мс, кто из потоков НЕ ждёт (значит, бежит или хочет GIL)."""
    me = threading.get_ident()
    while True:
        _wake.wait()
        _wake.clear()
        while _until > time.perf_counter():
            try:
                names = {t.ident: t.name for t in threading.enumerate()}
                seen = collections.Counter()
                for tid, fr in sys._current_frames().items():
                    if tid == me or fr is None or fr.f_code.co_name in _IDLE:
                        continue
                    name = names.get(tid, "?")
                    if name.startswith(_EXEMPT):
                        continue
                    seen[_sig(name, fr)] += 1
                with _lock:
                    _holders.update(seen)
            except Exception:
                pass
            time.sleep(_SAMPLE_SEC)


def _start_sampler() -> None:
    global _sampler_started
    if _sampler_started or not bool(getattr(config, "SVR_TRANSMIT_HOT_SAMPLE", True)):
        return
    with _lock:
        if _sampler_started:
            return
        _sampler_started = True
    threading.Thread(target=_sampler, daemon=True, name="hy_sampler").start()


def since(tok: tuple | None) -> str:
    """Для строки выстрела: сколько раз loop начал уступать с момента enter() и сколько мс уже
    отстоял (уступка, идущая в момент печати, в мс ещё не вошла)."""
    if tok is None:
        return "hy=off"
    with _lock:
        top = ",".join(f"{k}×{v}" for k, v in _holders.most_common(3))
        return f"hy={_stats['yields'] - tok[0]}/{_stats['yield_ms'] - tok[1]:.0f}ms" + (f" gil={top}" if top else "")


def get_stats() -> dict:
    with _lock:
        return dict(_stats)
