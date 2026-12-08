"""VT (05.11.2026): validity transactions Base — tx ждёт в пуле секвенсера, пока не выполнится условие на состояние.

`base_sendRawTransactionValidity(raw, {"validity": [predicate, …]})` на mainnet-sequencer.base.org. Условия (AND)
проверяются по состоянию прямо перед исполнением — в том числе ПОСЛЕ более ранней tx того же блока: проба VT
05.11 после Denim — 23/23 в том же блоке за триггером, при tip выше триггера — следующей tx (idx+1).
Невключённая tx на цепь не попадает; верхняя граница по номеру блока обязательна (срок ≤ 15 с у секвенсера mainnet,
в доках 60 — живой отказ «maximum validity window of 15 seconds», 05.11). Порядок между допустимыми и коды ошибок
доками не гарантированы («not yet stable») — судьбу nonce решает счётчик на цепи (chain_nonce), не текст ошибки.

Слоты агрегаторов Chainlink на Base (prestateTracer diff + архив, 05.11):
  hotVars — uint32 latestAggregatorRoundId на бите 48 (OCR2: слот 0xb, Dual/SVR: слот 0xd);
  Dual: uint32 latestSecondaryRoundId на бите 80 слота 0xd — его пишет разлок Atlas (SecondaryRoundIdUpdated),
        сверено: 53551146 (11943 → 11974), 53549721 (11940 → 11943);
  цена раунда R: младшие 192 бита слота keccak(R, p): OCR2 p=12 (cbETH), Dual p=17 (WETH).
"""
from __future__ import annotations

import threading
import time

import requests

import config

DUAL_HOTVARS_SLOT = 0xD
OCR2_HOTVARS_SLOT = 0xB
ROUND_BIT = 48
SECONDARY_BIT = 80
U32 = 0xFFFFFFFF

_session = requests.Session()
_lock = threading.Lock()
_stats = {"sent": 0, "errors": 0, "last_error": ""}


def seq_url() -> str:
    return str(getattr(config, "RPC_SEQUENCER_DIRECT", "") or "https://mainnet-sequencer.base.org")


def h32(x: int) -> str:
    return "0x" + int(x).to_bytes(32, "big").hex()


def pred_storage(addr: str, slot: int, op: str, value: int, mask: int | None = None) -> dict:
    p = {"address": addr, "slot": h32(slot), "op": op, "value": hex(int(value))}
    if mask is not None:
        p["mask"] = hex(int(mask))
    return {"type": "storage", "params": p}


def pred_block(op: str, n: int) -> dict:
    return {"type": "block_number", "params": {"op": op, "value": hex(int(n))}}


def unlock_predicate(agg: str, round_id: int) -> dict:
    """Dual: latestSecondaryRoundId ≥ round_id — разлок Atlas раунда round_id (или более позднего)."""
    return pred_storage(agg, DUAL_HOTVARS_SLOT, ">=", (int(round_id) & U32) << SECONDARY_BIT, U32 << SECONDARY_BIT)


def read_dual_hot(agg: str, url: str | None = None, block: str = "latest") -> tuple[int, int]:
    """(latestAggregatorRoundId, latestSecondaryRoundId) агрегатора Dual — один eth_getStorageAt."""
    u = url or getattr(config, "RPC_PUBLICNODE", "") or config.RPC_NATIVE
    r = _session.post(u, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getStorageAt",
                               "params": [agg, hex(DUAL_HOTVARS_SLOT), block]}, timeout=4).json()
    v = int(r["result"], 16)
    return (v >> ROUND_BIT) & U32, (v >> SECONDARY_BIT) & U32


def fallback_urls() -> list:
    """VSF (10.11): узлы, которые передают base_sendRawTransactionValidity секвенсеру как есть (проба с прода
    10.11: ошибки предикатов «already expired / too far / unknown variant» дословно совпадают с секвенсером)."""
    raw = str(getattr(config, "VT_SEND_FALLBACK_URLS", "") or "")
    prim = seq_url().rstrip("/")
    return [u.strip() for u in raw.split(",") if u.strip() and u.strip().rstrip("/") != prim]


_pool = None
_pool_lock = threading.Lock()


def _executor():
    global _pool
    with _pool_lock:
        if _pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="vt_send")
        return _pool


def _post_one(url: str, raw_hex: str, preds: list, timeout: float) -> tuple[str, str]:
    """('ok', hash) | ('known', '') | ('err', ответ узла) | ('net', сбой сети — судьба tx неизвестна)."""
    try:
        r = _session.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "base_sendRawTransactionValidity",
                                     "params": [raw_hex, {"validity": preds}]}, timeout=timeout).json()
    except Exception as e:  # noqa: BLE001
        return "net", f"{type(e).__name__}: {str(e)[:160]}"
    if "error" in r:
        err = str(r["error"])[:200]
        return ("known", err) if classify(err) == "known" else ("err", err)
    return "ok", str(r.get("result") or "")


def _tx_hash(raw: bytes) -> str:
    from eth_utils import keccak
    return "0x" + keccak(bytes(raw)).hex()


def send(raw: bytes, preds: list, timeout: float = 3.0) -> tuple[bool, str]:
    """(True, tx_hash) — секвенсер принял в пул условных; (False, ошибка). Не бросает.

    VSF (10.11, пролив 13:30): секвенсер в пролив не отвечал 3 с (`ReadTimeout`) — VTS2 cbXRP 2449 ($883) и
    SOL 2176 не ушли. Хедж: нет ответа секвенсера за VT_SEND_HEDGE_MS → та же tx параллельно в запасные узлы;
    первый принявший — успех, «already known» — тоже (tx уже в пуле). Ответ-отказ секвенсера (не сеть) — вердикт
    сразу, без запасных. 0 — как было (только секвенсер)."""
    raw_hex = "0x" + bytes(raw).hex()
    hedge_ms = float(getattr(config, "VT_SEND_HEDGE_MS", 0) or 0)
    fbs = fallback_urls() if hedge_ms > 0 else []
    if not fbs:
        kind, res = _post_one(seq_url(), raw_hex, preds, timeout)
        return _finish(raw, kind, res, "seq")
    from concurrent.futures import FIRST_COMPLETED, wait
    ex = _executor()
    futs = {ex.submit(_post_one, seq_url(), raw_hex, preds, timeout): "seq"}
    done, _ = wait(list(futs), timeout=hedge_ms / 1000.0)
    if done:
        f = next(iter(done))
        kind, res = f.result()
        if kind != "net":
            return _finish(raw, kind, res, "seq")
    with _lock:
        _stats["hedged"] = _stats.get("hedged", 0) + 1
    for u in fbs:
        futs[ex.submit(_post_one, u, raw_hex, preds, timeout)] = u
    pending, errs, first_err = set(f for f in futs if not (f in done)), [], None
    if done:
        errs.append(f"seq {next(iter(done)).result()[1][:80]}")
    deadline = time.time() + timeout + 0.2
    while pending:
        d, pending = wait(pending, timeout=max(0.0, deadline - time.time()), return_when=FIRST_COMPLETED)
        if not d:
            break
        for f in d:
            kind, res = f.result()
            if kind in ("ok", "known"):
                src = futs[f]
                with _lock:
                    _stats["via_fallback" if src != "seq" else "via_seq_late"] = \
                        _stats.get("via_fallback" if src != "seq" else "via_seq_late", 0) + 1
                print(f"[VT] send hedged → {kind} via {src if src == 'seq' else src.split('//')[-1]} "
                      f"(секвенсер молчал > {hedge_ms:.0f} мс)")
                return _finish(raw, kind, res, src)
            errs.append(f"{futs[f].split('//')[-1][:24] if futs[f] != 'seq' else 'seq'} {res[:80]}")
            if kind == "err" and first_err is None:
                first_err = res
                # отказ узла — это ответ секвенсера (узлы передают его дословно): вердикт, зависший не ждём
                return _finish(raw, "err", first_err, futs[f])
    if first_err is not None:
        return _finish(raw, "err", first_err, "hedge")
    return _finish(raw, "net", "; ".join(errs)[:300] or "hedge: нет ответа", "hedge")


def _finish(raw: bytes, kind: str, res: str, src: str) -> tuple[bool, str]:
    if kind in ("ok", "known"):
        with _lock:
            _stats["sent"] += 1
        return True, (res if kind == "ok" and res else _tx_hash(raw))
    with _lock:
        _stats["errors"] += 1
        _stats["last_error"] = res
    return False, res


def max_fee_wei(base_wei: int, tip_wei: int, floor_wei: int = 0) -> int:
    """VTF (06.11): maxFee условной tx = base × VT_BASEFEE_MULT + tip. Tx стоит до 15 с, а допустимой становится
    в пролив (полные блоки → base растёт) — при 2× она могла стать невключаемой ровно в нужный миг. Платим всё
    равно фактический base; множитель влияет только на проверку баланса. floor — при замене тем же nonce
    maxFee тоже обязан вырасти (иначе underpriced)."""
    mult = float(getattr(config, "VT_BASEFEE_MULT", 4.0))
    return max(int(int(base_wei) * mult) + int(tip_wei), int(floor_wei))


def classify(err: str) -> str:
    """Текст ошибки секвенсера → underpriced | known | nonce_low | window | other. Коды «not yet stable» (доки):
    решения о nonce на этом не строим — только повтор/ожидание."""
    e = (err or "").lower()
    if "nonce too low" in e or "nonce is too low" in e or "already been used" in e:
        return "nonce_low"
    if "underpriced" in e or ("replacement" in e and "fee" in e):
        return "underpriced"
    if "already known" in e or "known transaction" in e or "already imported" in e:
        return "known"
    if "validity window" in e:
        return "window"
    return "other"


_nonce_seen: dict = {}                 # NM (10.11): адрес → максимум счётчика nonce, виденный с цепи


def note_nonce(addr: str, n: int) -> None:
    """NM: счётчик цепи не меньше n (подтверждено цепью: чтение, «nonce too low: next nonce N»)."""
    a = addr.lower()
    with _lock:
        if int(n) > _nonce_seen.get(a, -1):
            _nonce_seen[a] = int(n)


def chain_nonce(addr: str) -> int | None:
    """Счётчик nonce адреса в latest — арбитр «легла / не легла». None — RPC не ответил (не вердикт!).
    Бесключевые узлы первыми (холодный путь).
    NM (пролив 10.11 15:35:43): publicnode за балансировщиком — две реплики подряд ответили 243 и 242; settle по 242
    откатил ЛЕГШИЙ nonce (взятие cbXRP 2459) → 10 раундов «nonce too low» 4.5 мин до NONCE_SYNC. Счётчик цепи не
    убывает — ответ ниже уже виденного = отставшая реплика: возвращаем максимум."""
    urls = [u for u in (getattr(config, "RPC_PUBLICNODE", ""), getattr(config, "RPC_NATIVE", "")) if u]
    for u in urls:
        try:
            r = _session.post(u, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionCount",
                                       "params": [addr, "latest"]}, timeout=4).json()
            if "result" in r:
                n = int(r["result"], 16)
                a = addr.lower()
                with _lock:
                    seen = _nonce_seen.get(a, -1)
                    if n > seen:
                        _nonce_seen[a] = n
                    elif n < seen:
                        _stats["nonce_stale"] = _stats.get("nonce_stale", 0) + 1
                        n = seen
                return n
        except Exception:  # noqa: BLE001
            continue
    return None


_NONCE_LOW_RE = None


def nonce_too_low_next(res) -> int | None:
    """«nonce too low: next nonce N, tx nonce M» → N (счётчик цепи у узла); иначе None."""
    global _NONCE_LOW_RE
    import re
    if _NONCE_LOW_RE is None:
        _NONCE_LOW_RE = re.compile(r"nonce too low: next nonce (\d+)")
    m = _NONCE_LOW_RE.search(str(res))
    return int(m.group(1)) if m else None


def settle(addr: str, nonces: list) -> tuple[list, list, bool]:
    """Нонсы условных tx полосы после их срока → (израсходованные, свободные — к откату сверху вниз, ok).
    ok=False — счётчик не прочитан: НИЧЕГО не откатывать (сбой RPC ≠ «не легла»)."""
    n = chain_nonce(addr)
    if n is None:
        return [], [], False
    used = sorted(x for x in nonces if x < n)
    free = sorted((x for x in nonces if x >= n), reverse=True)
    return used, free, True


def stats() -> dict:
    with _lock:
        return dict(_stats, t=time.time())
