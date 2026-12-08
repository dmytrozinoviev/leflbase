"""
Armed-очередь Morpho — F2 из разбора пролива 30/31.08
(`docs/fixes/2026-08-31_PROLIV_CBXRP_CONFIRM_BLOCKS_PRECONF.md`).

ЧТО ЧИНИТ
─────────
За ночь 30/31.08 гейт увидел 49 позиций на $4 903, довёл их до ончейн-confirm'а и сам же
отсёк — `MORPHO_CONFIRM / onchain_hf_ge_1`, дельта `hf_onchain − hf_model` КОНСТАНТНА
внутри рынка (+0.0053), т.е. разница ровно в одном числе: цене оракула. Модель считала по
preconf-цене, confirm — по состоянию, где transmit ещё не приземлился.

И дальше — то, что делало промах окончательным: `return False` **выбрасывал кандидата
навсегда**. Триггером было ценовое событие; оно отработало, новая цена больше не меняется,
значит нового пробуждения по ней не будет. Единственный путь, который мог бы подобрать
позицию позже (`fire_sweeper` по `pos.onchain_hf`), питается refresh-воркером с циклом
admission 55–64 минуты — к тому моменту позицию давно забрали.

F1 (confirm на preconf-состоянии) убирает основную причину расхождения. Эта очередь —
страховка на всё остальное: preconf-эндпоинт не ответил, transmit ещё не попал даже во
флешблок, узел отстал. Кандидат не выбрасывается, а перепроверяется каждые
`MORPHO_ARMED_RECHECK_MS` в течение `MORPHO_ARMED_TTL_SEC` (≈3 блока Base).

ГРАНИЦЫ
───────
Взводим ТОЛЬКО когда единственная причина отказа — «ончейн-цена ещё старая»:
  • модельный HF ниже порога исполнения (мы реально хотели стрелять), И
  • confirm вернул явное `False` (здорова), а не `None` (не смогли прочитать), И
  • ончейн-HF при этом лежит в узкой окрестности единицы, И
  • по активу есть свежий preconf-пендинг (transmit в пути).
`None` (RPC-ошибка) не взводит: fail-closed означает «не знаем» — там повтор не в
состоянии гонки, а в состоянии слепоты, и лечится он RPC-контуром (F5), а не очередью.

В памяти, без БД (RULE 2 — никакой БД в execution pipeline). Все структуры под одним
локом, размер жёстко ограничен `MORPHO_ARMED_MAX`.
"""

from __future__ import annotations

import threading
import time

import config

_TTL_SEC = float(getattr(config, "MORPHO_ARMED_TTL_SEC", 14.0))
_MAX = int(getattr(config, "MORPHO_ARMED_MAX", 64))
# H2-2 (разбор 2026-09-15): сколько держать кандидата ПОСЛЕ apply_ts.
_APPLY_GRACE = float(getattr(config, "MORPHO_ARMED_APPLY_GRACE_SEC", 4.0))

_lock = threading.Lock()
# borrower → {"asset", "pos", "hf_model", "armed_at", "expires_at", "attempts"}
_armed: dict = {}
_stats = {"armed": 0, "rechecks": 0, "fired": 0, "expired": 0}


def enabled() -> bool:
    return bool(getattr(config, "MORPHO_ARMED_QUEUE_ENABLED", True))


def _deadline(asset: str, now: float) -> float:
    """H2-2: дедлайн обязан пережить окно применения SVR-раунда.

    🔴 До 2026-09-15 TTL был 6 с, а cutoff DualAggregator'а на Base — 10 с (замер:
    AnswerUpdated в блоке 51347148 ts=1789483643 → цена оракула Morpho сменилась в
    51347154 ts=1789483655). То есть кандидат, взведённый неприземлившимся transmit'ом,
    протухал за 4 с ДО того, как его вообще можно было исполнить. Heartbeat 15.09
    печатал результат прямым текстом: `armed=8, recheck=24, fired=0, exp=6`.

    Базовый TTL поднят выше cutoff'а, но и он остаётся эвристикой; когда scheduler знает
    точный `apply_ts`, дедлайн тянется до него плюс grace — это не «подержать подольше»,
    а ровно тот момент, ради которого кандидат и взводился."""
    dl = now + _TTL_SEC
    try:
        from cache.price_cache import get_apply_window as _win
        w = _win(asset)
        if w and w[0] > now:
            dl = max(dl, w[0] + _APPLY_GRACE)
    except Exception:
        pass
    return dl


def arm(borrower: str, asset: str, pos, hf_model: float, *, now: float | None = None) -> bool:
    """Взвести (или продлить) кандидата. True — взведён/продлён.

    Продление, а не повторное взведение: дедлайн считается от ПЕРВОГО взведения, иначе
    кандидат, который перепроверяется и каждый раз получает «ещё старая цена», жил бы
    вечно и держал бы место в очереди.

    Единственное исключение (H2-2) — появление apply-окна ПОЗЖЕ взведения: транзакция
    приземлилась в агрегатор уже после того, как мы взвелись по preconf-цене, и теперь
    точный момент применения известен. Дедлайн тянется до него, но только ВПЕРЁД и
    только до `apply_ts + grace` — бесконечно продлевать кандидата это не позволяет."""
    if not enabled():
        return False
    now = now or time.time()
    with _lock:
        cur = _armed.get(borrower)
        if cur is not None:
            cur["pos"] = pos
            cur["hf_model"] = hf_model
            cur["expires_at"] = max(cur["expires_at"], _deadline(asset, now))
            return True
        if len(_armed) >= _MAX:
            return False
        _armed[borrower] = {
            "asset": asset, "pos": pos, "hf_model": hf_model,
            "armed_at": now, "expires_at": _deadline(asset, now), "attempts": 0,
        }
        _stats["armed"] += 1
        return True


def disarm(borrower: str, *, fired: bool = False) -> None:
    with _lock:
        if _armed.pop(borrower, None) is not None and fired:
            _stats["fired"] += 1


def due(now: float | None = None) -> list:
    """Снимок взведённых кандидатов к перепроверке; протухшие удаляются здесь же.
    Возвращает [(borrower, entry)] — копии записей, безопасные для await'а вызывающим."""
    now = now or time.time()
    out: list = []
    with _lock:
        for borrower in list(_armed.keys()):
            entry = _armed[borrower]
            if now >= entry["expires_at"]:
                _armed.pop(borrower, None)
                _stats["expired"] += 1
                continue
            entry["attempts"] += 1
            _stats["rechecks"] += 1
            out.append((borrower, dict(entry)))
    return out


def count() -> int:
    with _lock:
        return len(_armed)


def stats() -> dict:
    with _lock:
        return dict(_stats, pending=len(_armed))


def reset() -> None:
    """Только для тестов."""
    with _lock:
        _armed.clear()
        for k in _stats:
            _stats[k] = 0
