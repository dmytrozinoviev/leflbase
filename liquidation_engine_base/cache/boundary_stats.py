"""
boundary_stats — счётчики частот потоков через будущую границу процессов.

Этап 0.1 плана HOT_PATH_PROCESS_SPLIT (2026-06-12): перед выносом hot path в
отдельный процесс нужно знать фактические частоты потоков репликации (§6 плана):
position-мутации, watchlist upsert/evict, presign-записи, notify-тики, requeue,
малые кэши. Сутки прода с этими счётчиками = размерность IPC-транспорта.

Потоки (stream):
  pos_precompute    — запись pre_*-полей Position (breakdown/decision/gates inline)
  pos_liq_refresh   — liq_price + timestamps (attack_refresh, direct hf update)
  pos_touch         — stable-debt touch liq_price_updated_at (hf_worker)
  pos_corr          — corr_ratio_liq recompute (price_worker WS)
  pos_corr_hot      — corr_ratio_liq self-correction из hot path (CRL_DIVERGE)
  pos_onchain_hf    — record_onchain_hf (attack_refresh/breakdown/receipt)
  wl_upsert / wl_upsert_debt / wl_evict — watchlist add/remove
  presign_store / presign_invalidate    — presigned_tx_cache
  requeue_hot / requeue_warm / requeue_cold — positions_queue.add_addresses
  notify_update     — price_cache.notify_update тики (CEX-шторм виден здесь)
  price_write / oracle_price_write      — update_price / update_oracle_price
  avail_write / balancer_write / dex_liq_write / aggression_write — малые кэши

Лог раз в 60s: [BOUNDARY_STATS] счётчики за минуту + пиковая минута с момента
старта. Нулевой риск: только инкременты под локом, без зависимостей от проекта.
"""

import threading
import time

_lock = threading.Lock()
_counts: dict[str, int] = {}
_peaks: dict[str, int] = {}

_LOG_INTERVAL_SEC = 60.0


def bump(stream: str, n: int = 1) -> None:
    """Инкремент счётчика потока. Дёшево (lock + int) — можно звать из hot path."""
    with _lock:
        _counts[stream] = _counts.get(stream, 0) + n


def snapshot() -> dict[str, dict[str, int]]:
    """Текущие значения (для TG/отладки): {'current': {...}, 'peak_per_min': {...}}."""
    with _lock:
        return {"current": dict(_counts), "peak_per_min": dict(_peaks)}


def _log_loop() -> None:
    while True:
        time.sleep(_LOG_INTERVAL_SEC)
        with _lock:
            if not _counts:
                continue
            snap = dict(_counts)
            _counts.clear()
            for k, v in snap.items():
                if v > _peaks.get(k, 0):
                    _peaks[k] = v
            peaks = dict(_peaks)
        parts = " ".join(f"{k}={v}" for k, v in sorted(snap.items(), key=lambda x: -x[1]))
        peak_parts = " ".join(
            f"{k}={v}" for k, v in sorted(peaks.items(), key=lambda x: -x[1])
        )
        print(f"[BOUNDARY_STATS] 60s: {parts} | peak/min: {peak_parts}", flush=True)


threading.Thread(target=_log_loop, daemon=True, name="boundary_stats").start()
