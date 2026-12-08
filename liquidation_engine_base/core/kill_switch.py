import threading
import time

import config
import db.database as db
from config import (
    MAX_CONSECUTIVE_REVERTS,
    MAX_DAILY_LOSS_USD,
    MIN_AVG_PGR,
    KILL_SWITCH_SOFT_PAUSE_MIN,
)


# Global event — set when kill switch triggers (hard stop).
# Workers check this to stop execution permanently.
KILL_EVENT = threading.Event()

# Soft pause: execution_worker sleeps until this timestamp.
# Set by consecutive-revert protection or manual /pause command.
# Does NOT kill the thread — auto-resumes when time.time() >= EXEC_PAUSED_UNTIL.
EXEC_PAUSED_UNTIL: float = 0.0

# KS-MW (23.10.2026): своя пауза Moonwell (config.KILL_SWITCH_SPLIT_MW). Ставит её только серия/лосс
# Moonwell; EXEC_PAUSED_UNTIL при этом — только для прочих путей (Morpho). Ручные /pause, /resume — оба.
MW_PAUSED_UNTIL: float = 0.0
# MWACK (13.11): убытки Moonwell до этого момента квитированы владельцем — серия/технический/гонки считаются с него.
# Было: /resume обнулял MW_PAUSED_UNTIL, а следующая проверка тут же ставила паузу снова по скользящим 24 ч
# (13.11: $16.77 технического → пауза до 13:32 следующего дня). Старт — MOONWELL_KS_ACK_SINCE (unix), /resume — сейчас.
MW_ACK_SINCE: float = float(getattr(config, "MOONWELL_KS_ACK_SINCE", 0.0) or 0.0)


def ack_moonwell(now: float | None = None) -> None:
    """Ручное снятие паузы Moonwell: пауза 0, прошлые убытки не перезапускают её."""
    global MW_PAUSED_UNTIL, MW_ACK_SINCE
    MW_ACK_SINCE = time.time() if now is None else now
    MW_PAUSED_UNTIL = 0.0


def _split_mw() -> bool:
    return bool(getattr(config, "KILL_SWITCH_SPLIT_MW", False))


def _mw_path() -> str:
    from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL
    return EXEC_PATH_PROTOCOL_MOONWELL


def mw_paused(now: float | None = None) -> bool:
    """Пауза для выстрелов Moonwell: своя при KILL_SWITCH_SPLIT_MW, иначе общая (как было)."""
    now = time.time() if now is None else now
    return now < (MW_PAUSED_UNTIL if _split_mw() else EXEC_PAUSED_UNTIL)


class KillSwitch:

    # P2 #8 (2026-05-30): single-flight cache window. check() does up to 4 DB reads
    # (consecutive_reverts / daily_loss / count_opportunities / avg_pgr). sniper_loop
    # already throttles its tick to 10s (off the hot-fire path), but execution_worker
    # (if path E is reactivated) calls check() per-fire — this cache keeps DB out of the
    # per-fire path: only the first call within the window reads DB, the rest reuse the
    # result. A breach can be detected up to _CHECK_CACHE_SEC late — fine for a circuit
    # breaker. pause side-effects are idempotent (EXEC_PAUSED_UNTIL already set).
    _CHECK_CACHE_SEC: float = 2.0

    def __init__(self):
        # Only count reverts that happened in the current session.
        # Failures from previous runs must not trigger the kill switch on restart.
        self._session_start = time.time()
        self._mw_session_start = self._session_start   # KS-MW: серия Moonwell — со своей паузы
        self._race_since: float = 0.0       # KS-RACE: гонки — с конца прошлой паузы по гонкам (0 = 24 ч)
        self._mw_race_since: float = 0.0
        self._last_check_ts: float = 0.0
        self._last_check_result: tuple[bool, str] = (False, "")
        self._last_race_loss_log: float = 0.0   # FIX-2.5: throttle race-loss лога

    def check(self) -> tuple[bool, str]:
        """
        Check all kill switch conditions.
        Returns (triggered: bool, reason: str).
        Hard stop: sets KILL_EVENT.
        Soft stop: sets EXEC_PAUSED_UNTIL (consecutive reverts only).
        """

        if KILL_EVENT.is_set():
            return True, "already triggered"

        # Single-flight: reuse the last result within the cache window (DB out of per-fire path)
        _now = time.time()
        if _now - self._last_check_ts < self._CHECK_CACHE_SEC:
            return self._last_check_result
        # Stamp now (before the DB reads) so concurrent/per-fire calls within the window
        # short-circuit above — also prevents re-triggering pause_execution repeatedly.
        self._last_check_ts = _now
        self._last_check_result = (False, "")

        # KS-MW: Moonwell — своим счётчиком и своей паузой; ниже — все прочие пути без него.
        _scope: dict = {}
        if _split_mw():
            _scope = {"exclude_path": _mw_path()}
            try:
                self._check_moonwell(_now)
            except Exception as e:
                print(f"[KILL SWITCH] moonwell check error: {e}")

        # ── 1. Consecutive reverts → soft pause (not hard stop) ────────────
        # Slippage / network blips are transient; pause 5 min then auto-resume.
        # NOT_LIQUIDATABLE is excluded from the revert count (handled separately
        # with watchlist removal + exponential backoff per-borrower).
        # The multiplier defaults to 1 during the first Base live run: a burst of
        # technical reverts must not receive the former coverage-mode exemption.
        # It can be raised by env after live telemetry separates races from bugs.
        reverts = db.get_consecutive_reverts(since=self._session_start, **_scope)

        _reverts_threshold = MAX_CONSECUTIVE_REVERTS
        try:
            from cache.aggression_state import is_aggressive as _is_cascade
            if _is_cascade():
                _cascade_multiplier = max(
                    1, int(getattr(config, "MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER", 1))
                )
                _reverts_threshold = MAX_CONSECUTIVE_REVERTS * _cascade_multiplier
        except Exception:
            pass

        if reverts >= _reverts_threshold:
            reason = f"{reverts} consecutive reverts — pausing 5 min"
            self.pause_execution(5, reason)
            return False, ""  # don't kill the thread — just pause

        # KS-RACE: пауза уже идёт — триггеры потерь не перевыставляют её (раньше +45 мин и TG раз в 10 с).
        _loss_fix = bool(getattr(config, "KILL_SWITCH_LOSS_FIX", False))
        if _loss_fix and _now < EXEC_PAUSED_UNTIL:
            return False, ""

        # ── 2. Daily gas loss from failed txs → long SOFT pause (auto-resume) ──
        # HOT P1 #2 fix: was a permanent KILL_EVENT hard stop. daily_loss is a
        # rolling 24h window (db.get_daily_loss_usd, _since_hours(24)) — a cascade
        # of oracle-race reverts ($0.05 each) can breach $50 in the most profitable
        # window. Permanent stop = miss the whole cascade until manual restart.
        # Long soft pause gives a breather + TG alert, then auto-resumes when the
        # rolling window ages out. Permanent KILL_EVENT is reserved for manual
        # /stop_engine only.
        # FIX-2.5: pause-триггер считает только ТЕХНИЧЕСКИЙ loss. Газ ревертов
        # not_liquidatable/competitor (race-loss: стрельба в oracle-гонке, конкурент
        # успел раньше) — цена участия, бот за неё не глушится; при превышении
        # порога race-loss'ом пишем лог (видимость без паузы).
        daily_loss = db.get_daily_loss_usd(
            exclude_categories=("not_liquidatable", "competitor"), **_scope
        )

        if daily_loss > MAX_DAILY_LOSS_USD:
            reason = f"daily technical loss ${daily_loss:.2f} > ${MAX_DAILY_LOSS_USD}"
            self.pause_execution(KILL_SWITCH_SOFT_PAUSE_MIN, reason)
            return False, ""  # soft pause, not a hard stop

        # ── 2b. Race-loss (проигранные гонки) — СВОЙ потолок ───────────────────
        # Readiness №4 (2026-08-14): FIX-2.5 вывел not_liquidatable/competitor из
        # триггера #2 для Arbitrum, где реверт гонки стоил ≈$0.05. Под C1 (type-2 +
        # profit-пропорциональный tip) реверт, дошедший до MORPHO.liquidate, стоит
        # $30–60, а по обоим прежним триггерам он невидим: из технического лосса
        # исключён, в consecutive-счётчик после D1 не попадает. Двадцать гонок в
        # волатильный час = $600–1 200 без единого срабатывания. Порог ОТДЕЛЬНЫЙ,
        # чтобы не ломать смысл FIX-2.5: гонки по-прежнему не глушат бот на обычных
        # потерях, но потолок есть.
        _race_cap = float(getattr(config, "MAX_DAILY_RACE_LOSS_USD", 0.0) or 0.0)
        _need_total = _race_cap > 0 or _now - self._last_race_loss_log > 1800.0
        if _need_total:
            total_loss = db.get_daily_loss_usd(**_scope)
            race_loss = max(0.0, total_loss - daily_loss)
            if _loss_fix and self._race_since > 0:
                # KS-RACE: гонки — с конца прошлой паузы по гонкам, а не за 24 ч
                race_loss = max(0.0, db.get_daily_loss_usd(since=self._race_since, **_scope)
                                - db.get_daily_loss_usd(exclude_categories=("not_liquidatable", "competitor"),
                                                        since=self._race_since, **_scope))
            if _race_cap > 0 and race_loss > _race_cap:
                reason = (f"daily race loss ${race_loss:.2f} > ${_race_cap:.0f} "
                          f"(проигранные гонки; technical ${daily_loss:.2f})")
                if _loss_fix:
                    self.pause_execution(float(config.KILL_SWITCH_RACE_PAUSE_MIN), reason)
                    self._race_since = EXEC_PAUSED_UNTIL
                else:
                    self.pause_execution(KILL_SWITCH_SOFT_PAUSE_MIN, reason)
                return False, ""  # soft pause, not a hard stop
            if _now - self._last_race_loss_log > 1800.0 and total_loss > MAX_DAILY_LOSS_USD:
                # под порогом паузы, но выше технического — наблюдаемость без паузы
                self._last_race_loss_log = _now
                print(
                    f"[KILL SWITCH] daily race loss ${race_loss:.2f} "
                    f"(total ${total_loss:.2f}, technical ${daily_loss:.2f} ≤ ${MAX_DAILY_LOSS_USD}, "
                    f"race cap ${_race_cap:.0f}) — no pause (FIX-2.5)"
                )

        # ── 3. Average PGR too low (requires min 10 opportunities) → long SOFT pause
        n = db.count_opportunities(hours=24)

        if n >= 10:
            avg_pgr = db.get_avg_pgr(hours=24)
            if 0 < avg_pgr < MIN_AVG_PGR:
                reason = f"avg PGR {avg_pgr:.2f} < {MIN_AVG_PGR} (n={n})"
                self.pause_execution(KILL_SWITCH_SOFT_PAUSE_MIN, reason)
                return False, ""  # soft pause, not a hard stop

        return False, ""

    def _check_moonwell(self, now: float) -> None:
        """KS-MW: те же три триггера (серия, технический лосс, гонки) по executions.path = Moonwell,
        с порогами MOONWELL_*. Пока пауза Moonwell идёт — не перепроверяем (без повторных TG)."""
        if now < MW_PAUSED_UNTIL:
            return
        mw = _mw_path()
        ack = MW_ACK_SINCE
        _ack = {"since": ack} if ack > 0 else {}
        reverts = db.get_consecutive_reverts(since=max(self._mw_session_start, ack), path=mw)
        if reverts >= int(config.MOONWELL_MAX_CONSECUTIVE_REVERTS):
            self.pause_moonwell(5, f"{reverts} consecutive reverts")
            return
        technical = db.get_daily_loss_usd(exclude_categories=("not_liquidatable", "competitor"), path=mw, **_ack)
        if technical > float(config.MOONWELL_MAX_DAILY_LOSS_USD):
            self.pause_moonwell(KILL_SWITCH_SOFT_PAUSE_MIN, f"daily technical loss ${technical:.2f} > "
                                f"${config.MOONWELL_MAX_DAILY_LOSS_USD}")
            return
        race_cap = float(config.MOONWELL_MAX_DAILY_RACE_LOSS_USD or 0.0)
        if race_cap > 0:
            race = max(0.0, db.get_daily_loss_usd(path=mw, **_ack) - technical)
            _loss_fix = bool(getattr(config, "KILL_SWITCH_LOSS_FIX", False))
            if _loss_fix and ack > self._mw_race_since:
                self._mw_race_since = ack
            if _loss_fix and self._mw_race_since > 0:      # KS-RACE: с конца прошлой паузы по гонкам
                race = max(0.0, db.get_daily_loss_usd(path=mw, since=self._mw_race_since)
                           - db.get_daily_loss_usd(exclude_categories=("not_liquidatable", "competitor"),
                                                   path=mw, since=self._mw_race_since))
            win = 0.0
            if bool(getattr(config, "MOONWELL_KS_NET", True)):    # MKS: в пролив проигрыши покрыты взятыми
                try:
                    win = db.get_daily_win_usd(path=mw, since=self._mw_race_since if _loss_fix else 0.0)
                except Exception:
                    win = 0.0
            cap_eff = race_cap
            frac = float(getattr(config, "MOONWELL_RACE_LOSS_PROFIT_FRAC", 0.0) or 0.0)
            if frac > 0 and race - win > race_cap:   # MKP: порог — доля чистого выигрыша дня всех путей
                try:
                    cap_eff = max(race_cap, frac * db.get_daily_win_usd())
                except Exception:
                    cap_eff = race_cap
            if race - win > cap_eff:
                race = race - win
                self.pause_moonwell(float(config.KILL_SWITCH_RACE_PAUSE_MIN) if _loss_fix
                                    else KILL_SWITCH_SOFT_PAUSE_MIN,
                                    f"daily race loss ${race:.2f} > ${cap_eff:.0f} (technical ${technical:.2f}"
                                    + (f", net of wins ${win:.2f}" if win else "")
                                    + (f", порог {frac:g}×выигрыш дня" if cap_eff > race_cap else "") + ")")
                if _loss_fix:
                    self._mw_race_since = MW_PAUSED_UNTIL

    def pause_moonwell(self, minutes: float, reason: str):
        """KS-MW: мягкая пауза только выстрелов Moonwell; Morpho и прочие пути работают."""
        global MW_PAUSED_UNTIL
        MW_PAUSED_UNTIL = time.time() + minutes * 60
        self._mw_session_start = MW_PAUSED_UNTIL
        print(f"[KILL SWITCH] MOONWELL SOFT PAUSE {minutes:.0f}min: {reason} (Morpho не на паузе)")
        db.insert_kill_switch(f"MOONWELL SOFT_PAUSE {minutes:.0f}min: {reason}")
        try:
            from tg import notifier as _tg
            _tg.notify_engine_error("kill_switch", f"Moonwell soft pause {minutes:.0f}min — {reason}")
        except Exception:
            pass

    def pause_execution(self, minutes: float, reason: str):
        """Set a soft pause. execution_worker sleeps until pause expires then resumes.
        Resets the consecutive-revert window so the same streak doesn't re-trigger immediately.
        """
        global EXEC_PAUSED_UNTIL
        pause_secs = minutes * 60
        EXEC_PAUSED_UNTIL = time.time() + pause_secs
        # Move session_start forward so the current revert streak doesn't re-trigger
        # immediately after the pause expires — counts reverts fresh from this point.
        self._session_start = EXEC_PAUSED_UNTIL
        print(f"[KILL SWITCH] SOFT PAUSE {minutes:.0f}min: {reason}")
        db.insert_kill_switch(f"SOFT_PAUSE {minutes:.0f}min: {reason}")
        try:
            from tg import notifier as _tg
            _tg.notify_engine_error("kill_switch", f"soft pause {minutes:.0f}min — {reason}")
        except Exception:
            pass

    def _trigger(self, reason: str):
        print(f"[KILL SWITCH] TRIGGERED: {reason}")
        db.insert_kill_switch(reason)
        KILL_EVENT.set()
        try:
            from tg import notifier as _tg
            _tg.notify_kill_switch(reason)
        except Exception:
            pass
