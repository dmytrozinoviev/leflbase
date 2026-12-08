"""B4a — выстрел по времени в cutoff-гонке, ТЕНЕВОЙ режим (ревью le-base 27.09 §4.2).

Правило DualAggregator: новый раунд виден рынку в первом блоке с
`block.timestamp > recordedTimestamp + cutoff`. Время блока Base детерминировано
(ts(n) = genesis + 2·n), поэтому apply-блок N* известен в момент AnswerUpdated —
за 10 секунд до того, как цена станет реальной. Проверено дважды:

    transmit 51347148 (ts …643) → price() сменился в 51347154 (ts …655)   15.09
    transmit 50717969 (ts …285) → применение в 50717975 (ts …297)         cutoff-замер

Этот модуль НЕ стреляет. На каждый раунд Dual-фида он:
  1. считает N* и ts(N*);
  2. считает HF всех Morpho-позиций фида (обе ноги, соседи по агрегатору) по ЦЕНЕ РАУНДА
     из topics[1] — той же моделью, что гейт (`compute_live_hf_morpho`), без RPC;
  3. печатает `[SVR_SHOT] would fire N*=… borrower=…` для HF < SVR_SHOT_HF_MAX;
  4. после N* сверяет модель с цепью (SVR_SHOT_VERIFY): oracle.price() рынка в N*−1 и N*
     и Morpho `Liquidate` в N*…N*+1 — кто взял, с каким idx, пересечение с нашим списком.

Источники вызова: preconf (flashblocks_feed, видит раунд в строящемся блоке) и sealed
(svr_apply_scheduler). Дедуп по (актив, раунд) — первый выигрывает, второй только
отмечается в статистике (разница источников = наш запас времени).

B4b — БОЕВОЙ режим (SVR_SHOT_LIVE, только при morpho_v5_active). Для топ-кандидатов раунда,
в своём пуле потоков (preconf-фид не ждёт):
  1. одно чтение latestRoundData() фида на раунд — это та цена, которую сейчас отдаёт
     оракул Morpho; отношение r = цена раунда / применённая;
  2. свежее ончейн-чтение позиции (`_confirm_sync` гейта — суммы, начисление, oracle.price());
     oracle.price() и HF масштабируются на r^e, e — степень фида в САМОМ оракуле рынка
     (BASE_FEED — ×r, QUOTE_FEED — ÷r, не читает — не стреляем; 28.09 weETH/WETH):
     ровно то состояние, которое встретит транзакция в N*;
  3. пулы v5 дочитываются одним aggregate3, план и calldata v5, ставка «честной гонки»,
     try_claim, nonce, ПОДПИСЬ;
  4. корутина в горячем loop'е спит до ts(N*) + SVR_SHOT_SEND_OFFSET_SEC и отправляет
     обычным `_fire_async_coro` (broadcast, квитанции, MorphoSkipped → re-arm реактивного
     пути). Отмена — разлок Atlas, опоздание, kill switch; при отмене nonce откатывается,
     только если после нас его никто не брал, иначе выстрел уходит всё равно (v5 на здоровой
     позиции делает return за ~94k газа, а дыра в nonce держала бы чужой файр);
  5. сверка после N* печатает блок и idx нашей посадки рядом с победителями.

BR20a (13.10, SVR_SHOT_ON_UNLOCK) — тот же подписанный выстрел, но отправка — в миг, когда лента
флешблоков увидела разлок Atlas по фиду раунда (`on_unlock(..., "preconf")`), а не в ts(N*).
Цели, которые Atlas ликвидировал в той же транзакции, откатываются; разлока нет до t_send —
откат (no_unlock), ведёт реактивный путь. Ставка — с полом над бэкранерами (SVR_UNLOCK_TIP_MIN_GWEI).

BR20b (13.10, SVR_TRANSMIT_SHOT) — фид без SVR (cbETH, OCR2): цена применяется в блоке transmit.
Фоновый прогрев (`transmit_warm_worker`) заранее читает ончейн-состояние позиций у порога и раунд
фида; на AnswerUpdated во флешблоке (`on_transmit`) — состояние × r^e, план, подпись, отправка
сразу, без confirm на горячем пути.
"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import config
from services import base_time as _bt
from services import hot_prep as _hot_prep

_PRICE_SELECTOR = "0xa035b1fe"      # IOracle.price()
_LATEST_ROUND_SELECTOR = "0xfeaf968c"   # AggregatorV3.latestRoundData()
_lock = threading.Lock()
_shots: dict = {}                   # (asset, round) → shot dict
_SHOTS_MAX = 256
# RA (18.10): (asset, round) → ключ shot'а того же ev_blk. Поток угадывает раунд «последний + 1»;
# 19:39 cbXRP: поток 1866, лог 1865 — два shot'а на одну цену, разлок 1865 не нашёл подписанных 1866.
_alias: dict = {}
_cutoff_of: dict = {}               # asset → cutoff sec (пишет svr_apply_scheduler)
_stats = {"rounds": 0, "dup_sources": 0, "candidates": 0, "unlocked": 0,
          "verified": 0, "nstar_match": 0, "nstar_miss": 0, "verify_err": 0,
          "winners": 0, "winners_predicted": 0,
          # B4b
          "live_rounds": 0, "live_signed": 0, "live_sent": 0, "live_aborted": 0,
          "live_dry": 0, "landed_nstar": 0, "landed_early": 0, "landed_late": 0,
          "landed_missing": 0}
_live_skips: dict = {}              # причина → сколько (B4b, в сводку stats)
# TGM2 (30.10): (N*, цели) уже отправленных «наш раунд» — соседи агрегатора (cbBTC+tBTC) дают
# одно событие двумя раундами (12734/12735), второй пуш — дубль.
_round_pushed: dict = {}
_warm: dict = {}                    # BR20b: borrower → прогретое состояние (transmit_warm_once)
_tx_pool: ThreadPoolExecutor | None = None
_prep_pool: ThreadPoolExecutor | None = None
_prep_pool_lock = threading.Lock()


# ── время блоков ─────────────────────────────────────────────────────────────

# С4b (31.10): формулы — в services/base_time (до Denim genesis + 2·n, после — шаг 200 мс от якоря).

def block_ts(n: int) -> int:
    return _bt.ts(n)


def apply_block(ev_block: int, cutoff_sec: float) -> int:
    """Первый блок с ts > ts(ev_block) + cutoff. Строгое `>`: блок с ts ровно +cutoff
    раунд ещё НЕ применяет (замер 50717969 → 50717975, а не …974)."""
    return _bt.apply_block(ev_block, cutoff_sec)


def send_offset(n_star: int) -> float:
    """Отправка относительно t(N*): флешблоки — SVR_SHOT_SEND_OFFSET_SEC, Denim — свой (окно блока 200 мс)."""
    if int(n_star) >= _bt.denim_block():
        return float(getattr(config, "SVR_SHOT_SEND_OFFSET_DENIM_SEC", -0.30))
    return float(getattr(config, "SVR_SHOT_SEND_OFFSET_SEC", -2.3))


def set_cutoff(asset: str, cutoff_sec: float) -> None:
    _cutoff_of[asset] = float(cutoff_sec)


def cutoff_for(asset: str) -> float | None:
    return _cutoff_of.get(asset)


# ── модель ───────────────────────────────────────────────────────────────────

def _siblings(asset: str) -> list:
    try:
        from workers.svr_apply_scheduler import _siblings_of
        return list(_siblings_of(asset))
    except Exception:
        return [asset]


def _price_fn_at_round(syms: set, round_price: float):
    from workers.morpho_gate import _engine_price_fn

    def fn(sym: str):
        if sym in syms:
            return round_price
        return _engine_price_fn(sym)
    return fn


# ── какие фиды читает оракул рынка ───────────────────────────────────────────
# 28.09 11:02: раунд WETH/USD 5751 → выстрел по weETH/WETH (hf 1.0011 → «0.9993»), v5
# MorphoSkipped(healthy). Оракул этого рынка 0xce629400 читает ОДИН фид — BASE_FEED_1
# «weETH / eETH Exchange Rate», QUOTE_FEED пуст: ETH/USD в нём нет вообще, price() в
# N*−3…N*+5 не шелохнулась. Сторона ноги (залог/долг) не говорит, двигает ли раунд
# оракул: у LST/WETH это курс, а не две USD-цены. Судим по самому оракулу:
# MorphoChainlinkOracleV2 — price ∝ BASE_FEED_1·BASE_FEED_2 / (QUOTE_FEED_1·QUOTE_FEED_2).
_ORACLE_FEED_SELECTORS = (("0xf50a4718", 1),    # BASE_FEED_1()
                          ("0xdc53858c", 1),    # BASE_FEED_2()
                          ("0x56095e11", -1),   # QUOTE_FEED_1()
                          ("0xacfbd39e", -1))   # QUOTE_FEED_2()
_oracle_feeds: dict = {}            # oracle lower → ((feed lower, ±1), …); () — не V2
_warm_inflight: set = set()


_tls = threading.local()


def _http() -> requests.Session:
    """TS (24.10): своя requests.Session на поток — keep-alive вместо TLS-рукопожатия на каждый eth_call/_rpc."""
    s = getattr(_tls, "session", None)
    if s is None:
        s = _tls.session = requests.Session()
    return s


def _eth_call_raw(to: str, data: str) -> tuple[str | None, bool]:
    """(результат, structural). structural=True — контракт ревертит/нет функции (факт о
    контракте, кэшируется); (None, False) — транспорт, повторим в следующий раз."""
    structural = False
    for url in _urls():
        try:
            r = _http().post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                         "params": [{"to": to, "data": data}, "latest"]},
                              timeout=4)
            j = r.json()
        except Exception:
            continue
        if "error" in j:
            if "revert" in str(j["error"]).lower():
                structural = True
                break
            continue
        res = j.get("result")
        if res is None:
            continue
        return res, False
    return None, structural


def _read_oracle_feeds(oracle: str) -> tuple | None:
    # PE-JITO (29.10): обёртка (MetaOracle JitoSOL/USDC) BASE_FEED_* ревертит — фиды читаем у её оракула V2
    inner = (getattr(config, "MORPHO_ORACLE_INNER", {}) or {}).get(str(oracle).lower())
    out = []
    for sel, sign in _ORACLE_FEED_SELECTORS:
        res, structural = _eth_call_raw(inner or oracle, sel)
        if structural or res == "0x":
            return ()                                 # не MorphoChainlinkOracleV2
        if res is None:
            return None
        addr = int(res, 16) & ((1 << 160) - 1)
        if addr:
            out.append(("0x" + format(addr, "040x"), sign))
    return tuple(out)


def oracle_feeds(oracle: str, fetch: bool = True) -> tuple | None:
    """Фиды оракула рынка со знаком (+1 база, −1 котировка). Неизменяемы — кэш навсегда.
    None — неизвестно (сбой RPC или fetch=False без кэша)."""
    if not oracle:
        return None
    key = str(oracle).lower()
    # LF (02.11 17:47:06, JitoSOL): чтение БЕЗ _lock. Loop (compute_live_hf_morpho → _oracle_basis_mult)
    # стоял 926 мс на этом замке, пока потоки подготовки раунда подписывали 12 выстрелов; разлок пришёл
    # через 0.5 с, хвост ушёл флешблоком позже 0xa8458A69. Значения неизменяемы (tuple), dict.get под GIL
    # атомарен; запись — по-прежнему под _lock.
    if not _feeds_loaded[0]:
        _load_feeds_snapshot()
    hit = _oracle_feeds.get(key)
    if hit is not None:
        return hit
    if not fetch:
        return None
    feeds = _read_oracle_feeds(key)
    if feeds is not None:
        with _lock:
            _oracle_feeds[key] = feeds
        _save_feeds_snapshot()
    return feeds


# OFS (09.11 WETH 12691): кэш фидов оракулов жил только в памяти → после рестарта перебор раунда (fetch=False) не
# знал, что оракул wstETH/WETH, weETH/WETH, cbETH/WETH читает только курс, а не ETH/USD → рынок не исключён →
# ложные цели (hf_model 0.9984, $349) → пачка в N* легла с price_gate ($3.4). Фиды неизменяемы — храним на диске.
_FEEDS_SNAP = "svr_oracle_feeds.json.gz"   # data/ (deploy: P data/*.json.gz)
_feeds_loaded = [False]
_feeds_saved = [0.0]


def _load_feeds_snapshot() -> int:
    _feeds_loaded[0] = True
    try:
        from services import warm_start as _ws
        data, _age = _ws.load(_FEEDS_SNAP, 10 * 365 * 86400.0)
        if not data:
            return 0
        n = 0
        with _lock:
            for k, v in data.items():
                if k not in _oracle_feeds:
                    _oracle_feeds[k] = tuple((str(f), int(sg)) for f, sg in v)
                    n += 1
        print(f"[SVR_SHOT] oracle feeds: {n} оракулов из снимка (OFS)")
        return n
    except Exception as e:  # noqa: BLE001
        print(f"[SVR_SHOT] oracle feeds snapshot load failed: {type(e).__name__}: {e}")
        return 0


def _save_feeds_snapshot(force: bool = False) -> None:
    now = time.time()
    if not force and now - _feeds_saved[0] < 30.0:
        return
    _feeds_saved[0] = now
    try:
        from services import warm_start as _ws
        with _lock:
            payload = {k: [list(x) for x in v] for k, v in _oracle_feeds.items()}
        _ws.save(_FEEDS_SNAP, payload)
    except Exception as e:  # noqa: BLE001
        print(f"[SVR_SHOT] oracle feeds snapshot save failed: {type(e).__name__}: {e}")


def feed_exponent(oracle: str, syms, fetch: bool = True) -> int | None:
    """Степень, в которой цена раунда входит в oracle.price(): +1 база, −1 котировка,
    0 — оракул этот фид не читает (раунд HF не двигает), None — неизвестно."""
    feeds = oracle_feeds(oracle, fetch=fetch)
    if feeds is None:
        return None
    cl = getattr(config, "CHAINLINK_FEEDS", {}) or {}
    targets = {str(cl[s]).lower() for s in syms if cl.get(s)}
    return sum(sign for f, sign in feeds if f in targets)


def _warm_oracles(oracles) -> None:
    """Фоном дочитать фиды оракулов, которых нет в кэше (сканер работает без RPC)."""
    global _prep_pool
    todo = []
    with _lock:
        for o in oracles:
            k = str(o).lower()
            if k and k not in _oracle_feeds and k not in _warm_inflight:
                _warm_inflight.add(k)
                todo.append(k)
    if not todo:
        return

    def run():
        for k in todo:
            try:
                oracle_feeds(k)
            except Exception:
                pass
            finally:
                with _lock:
                    _warm_inflight.discard(k)
            time.sleep(0.25)              # общие SVR-урлы уже ловят 429 — не давим
        _save_feeds_snapshot(force=True)  # OFS: всё дочитанное — на диск сразу
    if _fast_prep():                      # PR2132-A: прогрев не занимает потоки подготовки раунда
        _warm_pool().submit(run)
        return
    with _prep_pool_lock:
        if _prep_pool is None:
            _prep_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="svr_shot")
    _prep_pool.submit(run)


_warm_pool_ref: list = []


def _warm_pool() -> ThreadPoolExecutor:
    with _prep_pool_lock:
        if not _warm_pool_ref:
            _warm_pool_ref.append(ThreadPoolExecutor(max_workers=1, thread_name_prefix="svr_warm_oracle"))
    return _warm_pool_ref[0]


# BR12: расхождения выбора якоря последнего скана этого потока — для строки раунда
_anchor_alt_last = threading.local()


_pf_stats = {"rounds": 0, "skipped": 0, "full": 0, "checks": 0, "miss": 0}


def _prefilter_hf(rec: dict, fn) -> float | None:
    """PF (08.11 пролив): грубая оценка HF по раунду без оракульного базиса — якорь × отношение цен (две выборки
    словаря). None — нечем оценить (полный расчёт). Перебор cbBTC (≈5.9k позиций) в пролив шёл 4–6.8 с вместо
    0.6 (процесс делит одно ядро GIL с горячим циклом) → план VT6 после разлока Atlas (14505/14506 `vt late`)."""
    hf_a = float(rec.get("hf_anchor", 0.0) or 0.0)
    a_c = float(rec.get("anchor_p_coll", 0.0) or 0.0)
    a_l = float(rec.get("anchor_p_loan", 0.0) or 0.0)
    if hf_a <= 0 or a_c <= 0 or a_l <= 0:
        return None
    p_c = fn(rec.get("collateral_symbol", ""))
    p_l = fn(rec.get("debt_symbol", ""))
    if not p_l and rec.get("debt_symbol", "") in config.STABLECOINS:
        p_l = 1.0
    if not p_c or not p_l or p_c <= 0 or p_l <= 0:
        return None
    return min(hf_a, hf_a * (p_c / a_c) / (p_l / a_l))


def scan_candidates(syms: list, round_price: float, prefilter: bool | None = None) -> tuple[list, int, dict]:
    """[(borrower, record, hf_now, hf_round, prize_usd)] с HF по раунду < порога, по
    убыванию приза; сколько позиций просмотрено; {market_id: oracle} ВСЕХ рынков фида
    (сверка ищет победителей по всем, а не только там, где мы что-то предсказали)."""
    from cache import morpho_asset_index as _aidx
    from cache import morpho_record_cache as _rec
    from services.morpho_positions_fetcher import compute_live_hf_morpho
    from workers.morpho_gate import _engine_price_fn

    fn_round = _price_fn_at_round(set(syms), round_price)
    hf_max = float(getattr(config, "SVR_SHOT_HF_MAX", 1.0))
    pf_max = float(getattr(config, "SVR_SHOT_PREFILTER_HF", 1.10) or 0.0)
    if prefilter is None:
        prefilter = pf_max > 0
    pf_skip = 0
    fe_memo: dict = {}
    fe_unknown: set = set()
    seen: set = set()
    out: list = []
    markets: dict = {}
    alt_diff: list = []
    _anchor_alt_last.diff = alt_diff
    for sym in syms:
        for b in _aidx.borrowers_for(sym):
            if b in seen:
                continue
            seen.add(b)
            if not len(seen) & 63:
                _hot_prep.wait_if_hot()   # HY/FT: подпись transmit идёт — перебор (до N* 10 с) подождёт
            rec = _rec.get(b)
            if not rec:
                continue
            _orc = rec.get("oracle")
            _fe = fe_memo.get(_orc)       # PF: одна проверка на оракул за перебор (десятки рынков на тысячи позиций)
            if _fe is None:
                _fe = fe_memo[_orc] = feed_exponent(_orc, syms, fetch=False)
            if _fe == 0:
                continue                  # оракул рынка этот фид не читает (только из кэша)
            if _fe is None and _orc and bool(getattr(config, "SVR_SHOT_UNKNOWN_FEEDS_SKIP", True)):
                # OFS (09.11): фиды оракула неизвестны (новый рынок / нет снимка) — в цели не берём (fail-closed: WETH 12691
                # LST/WETH «цели» после рестарта легли с price_gate), дочитываем фоном к следующему раунду
                fe_unknown.add(str(_orc).lower())
                if rec.get("market_id"):
                    markets.setdefault(str(rec["market_id"]), str(_orc))
                continue
            # MP2 (27.10): рынок в сверку — только если его оракул фид раунда не исключил. Было до проверки:
            # verify «раунда cbBTC» 08.10 N*=52341841 засчитал 25 ликвидаций cbETH/USDC (оракул — только CBETH/USD).
            if rec.get("market_id") and rec.get("oracle"):
                markets.setdefault(str(rec["market_id"]), str(rec["oracle"]))
            if prefilter:
                _pf = _prefilter_hf(rec, fn_round)     # PF: далёкие от 1 — без полного расчёта (и без alt-якоря)
                if _pf is not None and _pf > pf_max:
                    pf_skip += 1
                    continue
            try:
                hf_round = compute_live_hf_morpho(rec, fn_round)
            except Exception:
                hf_round = None
            # BR12 (F13): запись заякорена в окне transmit→apply — что дал бы другой якорь
            _alt_c = float(rec.get("anchor_alt_p_coll") or 0.0)
            _alt_l = float(rec.get("anchor_alt_p_loan") or 0.0)
            if _alt_c > 0 or _alt_l > 0:
                _r2 = dict(rec)
                if _alt_c > 0:
                    _r2["anchor_p_coll"] = _alt_c
                if _alt_l > 0:
                    _r2["anchor_p_loan"] = _alt_l
                try:
                    _hf_alt = compute_live_hf_morpho(_r2, fn_round)
                except Exception:
                    _hf_alt = None
                _in = hf_round is not None and hf_round < hf_max
                _in_alt = _hf_alt is not None and _hf_alt < hf_max
                if _in != _in_alt:
                    alt_diff.append(("+" if _in_alt else "-", b, hf_round, _hf_alt))
            if hf_round is None or hf_round >= hf_max:
                continue
            try:
                hf_now = compute_live_hf_morpho(rec, _engine_price_fn)
            except Exception:
                hf_now = None
            prize = float(rec.get("debt_usd", 0.0) or 0.0) * float(rec.get("liq_bonus", 0.0) or 0.0)
            out.append((b, rec, hf_now, hf_round, prize))
    out.sort(key=lambda c: -c[4])
    _anchor_alt_last.pf_skip = pf_skip
    if fe_unknown:
        print(f"[SVR_SHOT] oracle feeds unknown: {len(fe_unknown)} оракулов вне целей раунда {'+'.join(syms)} "
              f"(OFS, дочитываю фоном)")
        try:
            _warm_oracles(fe_unknown)
        except Exception:
            pass
    return out, len(seen), markets


def _prefilter_check(syms: list, round_price: float, got: list, asset: str, round_id: int) -> None:
    """PF: сверка фильтра — полный перебор раз в SVR_SHOT_PREFILTER_CHECK_EVERY раундов (в тихом рынке: очередь
    перебора пуста). miss — цели полного перебора, которых нет в отфильтрованном (должно быть 0)."""
    try:
        full, _n, _m = scan_candidates(syms, round_price, prefilter=False)
    except Exception as e:
        print(f"[SVR_SHOT] prefilter check error {asset}: {type(e).__name__}: {str(e)[:80]}")
        return
    have = {c[0] for c in got}
    miss = [c for c in full if c[0] not in have]
    with _lock:
        _pf_stats["checks"] += 1
        _pf_stats["miss"] += len(miss)
    print(f"[SVR_SHOT] prefilter check {asset} round={round_id} full={len(full)} filtered={len(got)} miss={len(miss)}"
          + (" " + ", ".join(f"{c[0][:10]} hf={c[3]:.4f}" for c in miss[:5]) if miss else ""))


def _oracle_order(cands: list, markets: dict) -> list:
    """Оракулы для сверки: сначала рынки кандидатов по убыванию приза, затем все рынки фида."""
    out: list = []
    for c in cands:
        o = c[1].get("oracle")
        if o and str(o) not in out:
            out.append(str(o))
    for o in sorted(set(markets.values())):
        if o not in out:
            out.append(o)
    return out


# ── вход ─────────────────────────────────────────────────────────────────────

def on_round(asset: str, round_id: int, round_price: float, ev_block: int,
             cutoff_sec: float | None, source: str, now: float | None = None) -> dict | None:
    """AnswerUpdated Dual-фида. Возвращает shot (для тестов) или None."""
    shot = _round_head(asset, round_id, round_price, ev_block, cutoff_sec, source, now)
    if shot is None:
        return None
    return _round_scan(shot)


def on_round_async(asset: str, round_id: int, round_price: float, ev_block: int,
                   cutoff_sec: float | None, source: str) -> dict | None:
    """FT (28.10): то же, но перебор книги — в потоке svr_round, а не в вызывающем.

    Поток ленты звал on_round синхронно: перебор cbBTC (5776 позиций) p50 182 / p90 733 мс, max 22.6 с,
    и всё это время лента не читала кадры (14:50:28 — следующие кадры +104 / +202 мс): разлок Atlas
    (путь 1), transmit cbETH/AERO (путь 2), раунды MW ждали. До N* — 10–12 с, спешить переборы некуда.
    Заготовка shot'а регистрируется здесь же (N*, t* известны до перебора): разлок, пришедший во время
    перебора, помечает её, и подпись после перебора уходит сразу (_late_go в _sign_one)."""
    shot = _round_head(asset, round_id, round_price, ev_block, cutoff_sec, source, None)
    if shot is None:
        return None
    _round_pool().submit(_round_scan_safe, shot)
    return shot


_round_pool_ref: list = []


def _round_pool() -> ThreadPoolExecutor:
    with _prep_pool_lock:
        if not _round_pool_ref:
            _round_pool_ref.append(ThreadPoolExecutor(max_workers=1, thread_name_prefix="svr_round"))
    return _round_pool_ref[0]


def _round_scan_safe(shot: dict) -> None:
    try:
        _round_scan(shot)
    except Exception as e:
        print(f"[SVR_SHOT] on_round error {shot.get('asset')}: {type(e).__name__}: {str(e)[:120]}")


def _round_head(asset: str, round_id: int, round_price: float, ev_block: int,
                cutoff_sec: float | None, source: str, now: float | None) -> dict | None:
    """Дедуп источников, двойник по блоку и заготовка shot'а — под одним замком (без перебора)."""
    if not enabled():
        return None
    if not asset or round_price <= 0 or ev_block <= 0:
        return None
    if cutoff_sec is None:
        cutoff_sec = cutoff_for(asset)
    if cutoff_sec is None:
        return None                   # не Dual / не забутстраплен — судить нечем
    now = time.time() if now is None else now
    key = (asset, int(round_id))
    n_star = apply_block(ev_block, cutoff_sec)
    syms = _siblings(asset)
    shot = {
        "asset": asset, "round": int(round_id), "price": float(round_price),
        "ev_block": int(ev_block), "cutoff": float(cutoff_sec),
        "n_star": n_star, "t_star": _bt.t(n_star), "planned_at": now, "source": source,
        "sources": {source: now}, "syms": syms, "key": key,
        "borrowers": [], "markets": [], "oracles": [], "prize": 0.0, "unlocked": False,
        "cands": [], "live": [], "scanning": True,
    }
    with _lock:
        prev = _shots.get(key)
        if prev is not None:
            if source not in prev["sources"]:
                prev["sources"][source] = now
                _stats["dup_sources"] += 1
                lead = prev["sources"][source] - prev["planned_at"]
                print(f"[SVR_SHOT] {asset} round={round_id} {source} +{lead * 1000:.0f}ms "
                      f"после {prev['source']}")
            return None
        twin = _twin_by_block(asset, int(ev_block), syms)
        if twin is not None:
            _alias[key] = twin
            _shots[twin]["sources"].setdefault(source, now)
            _stats["round_alias"] = _stats.get("round_alias", 0) + 1
            if len(_alias) > _SHOTS_MAX:
                for k in list(_alias)[:len(_alias) - _SHOTS_MAX]:
                    _alias.pop(k, None)
        else:
            _shots[key] = shot
            if len(_shots) > _SHOTS_MAX:
                for k in sorted(_shots, key=lambda k: _shots[k]["planned_at"])[:len(_shots) - _SHOTS_MAX]:
                    _shots.pop(k, None)
            _stats["rounds"] += 1
    if twin is not None:
        print(f"[SVR_SHOT] {asset} round={round_id} {source} = "
              f"{(twin[0] + ' ') if twin[0] != asset else ''}round={twin[1]} "
              f"(тот же ev_blk={ev_block}, номер из потока угадан)")
        return None
    return shot


def _round_scan(shot: dict) -> dict:
    """Перебор книги по цене раунда → цели shot'а, печать, подготовка (live), сверка после N*."""
    live = _live_enabled()
    key = shot["key"]
    syms = shot["syms"]
    t0 = time.time()
    cands, scanned, markets = scan_candidates(syms, shot["price"])
    scan_ms = (time.time() - t0) * 1000
    pf_skip = int(getattr(_anchor_alt_last, "pf_skip", 0) or 0)
    with _lock:
        _pf_stats["rounds"] += 1
        _pf_stats["skipped"] += pf_skip
        _pf_stats["full"] += scanned - pf_skip
        _pf_n = _pf_stats["rounds"]
    _pf_every = int(getattr(config, "SVR_SHOT_PREFILTER_CHECK_EVERY", 20) or 0)
    if (pf_skip and _pf_every > 0 and _pf_n % _pf_every == 0 and _round_pool_ref
            and _round_pool_ref[0]._work_queue.qsize() == 0):
        threading.Thread(target=_prefilter_check, args=(list(syms), shot["price"], list(cands), shot["asset"],
                                                         shot["round"]), daemon=True, name="svr_pf_check").start()
    with _lock:
        shot.update({
            "borrowers": [c[0] for c in cands],
            "markets": sorted(markets),
            # сверка N* — по оракулу рынка крупнейшего кандидата, иначе любого рынка фида;
            # verify() берёт первый, который фид раунда реально читает
            "oracles": _oracle_order(cands, markets),
            "prize": sum(c[4] for c in cands),
            "cands": [(c[0], c[4]) for c in cands],
            "scanning": False,
        })
        _stats["candidates"] += len(cands)
    n_star, t_star, round_id, round_price = shot["n_star"], shot["t_star"], shot["round"], shot["price"]
    lead_s = t_star - time.time()
    alt_diff = getattr(_anchor_alt_last, "diff", None) or []
    _add = sum(1 for d in alt_diff if d[0] == "+")
    print(f"[SVR_SHOT] round {'+'.join(syms)} round={round_id} price={round_price:.6f} "
          f"ev_blk={shot['ev_block']} N*={n_star} t(N*)={t_star} lead={lead_s:.1f}s via={shot['source']} "
          f"| scanned={scanned} would_fire={len(cands)} prize≈${shot['prize']:,.0f} "
          f"scan={scan_ms:.1f}ms pf={pf_skip}/{scanned} anchor_alt=+{_add}/-{len(alt_diff) - _add}"
          + (" unlocked_during_scan" if shot.get("unlocked") else ""))
    _aflag = "on" if getattr(config, "MORPHO_ANCHOR_APPLIED", False) else "off"
    for sign, b, h_used, h_alt in alt_diff[:int(getattr(config, "SVR_SHOT_LOG_MAX", 10))]:
        # «+» — другой якорь добавил бы цель, «−» — убрал бы; flag — какой якорь решает сейчас
        print(f"[SVR_SHOT] anchor_alt {sign} N*={n_star} borrower={b} "
              f"hf_round={'n/a' if h_used is None else f'{h_used:.4f}'} "
              f"alt={'n/a' if h_alt is None else f'{h_alt:.4f}'} flag={_aflag}")
    for b, rec, hf_now, hf_round, prize in cands[:int(getattr(config, "SVR_SHOT_LOG_MAX", 10))]:
        print(f"[SVR_SHOT] would fire N*={n_star} borrower={b} "
              f"{rec.get('collateral_symbol', '?')}/{rec.get('debt_symbol', '?')} "
              f"hf_now={f'{hf_now:.4f}' if hf_now is not None else 'n/a'} "
              f"hf_round={hf_round:.4f} debt=${float(rec.get('debt_usd', 0) or 0):,.0f} "
              f"prize≈${prize:,.0f} t_send<{t_star}")
    _warm_oracles(shot["oracles"])
    try:                                  # MSV (08.11): тень стоящей пачки R+1 — своим потоком
        from workers import msv as _msv
        _msv.on_round(shot)
    except Exception as _me:
        print(f"[MSV] hook error: {type(_me).__name__}: {_me}")
    if live and cands:
        _submit_prep(key)
    if cands:                             # V6 (30.10): отрезанные цели раунда — пачкой (план печатается всегда)
        try:
            from workers import v6_batch as _v6
            threading.Thread(target=_v6.on_round, args=(shot, cands), daemon=True, name="v6_round").start()
        except Exception as _ve:
            print(f"[V6] hook error: {type(_ve).__name__}: {_ve}")
    if getattr(config, "SVR_SHOT_VERIFY", True) and shot["oracles"]:
        delay = max(0.0, t_star + float(getattr(config, "SVR_SHOT_VERIFY_DELAY_SEC", 5.0)) - time.time())
        t = threading.Timer(delay, _verify_safe, args=(key,))
        t.daemon = True
        t.start()
    return shot


def on_unlock(asset: str, round_id: int, source: str = "sealed") -> list:
    """SecondaryRoundIdUpdated: Atlas разлочил раньше cutoff — гонка по времени не состоялась.

    BR20a (SVR_SHOT_ON_UNLOCK): подписанные выстрелы раунда не откатываются, а уходят СЕЙЧАС —
    разлок и есть момент, когда остаток становится ничьим (13.10 cbXRP: бэкранер через 349 мс).
    Цели, которые Atlas взял в той же транзакции (их Liquidate в той же выборке ленты), — откат.
    round_id=0 (окно scheduler'а не знало раунд) — все неразлоченные раунды фида, чей N* ещё впереди.
    Возвращает выстрелы, отправленные этим разлоком (для тестов)."""
    now = time.time()
    go: list = []
    drop: list = []
    notes: list = []                      # FBLAT: печать — после выстрелов (TeeLogger под замком)
    on = _unlock_enabled()
    # U1F (06.11): после Denim выстрел по разлоку ложится в N+2 — за metacall Atlas и стоящими tx не-Atlas. БД 14 дн:
    # ~300 попыток svr_unlock, 1 успех $0.04. SVR_SHOT_UNLOCK_FIRE=0 — подписанные выстрелы раунда на разлоке не
    # уходят, а откатываются (как цели, взятые Atlas); остаток раунда берёт пачка V6 (VT6 — тот же блок за
    # metacall). Выстрелы N* без разлока (cutoff) не затронуты.
    fire = bool(getattr(config, "SVR_SHOT_UNLOCK_FIRE", True))
    nofire = 0
    try:                                  # V6: раунды фида разлочены — пачка уходит на ставке гонки
        from workers import v6_batch as _v6
        for _sym in _siblings(asset):
            _v6.on_unlock(_sym)
    except Exception:
        pass
    with _lock:
        for sym in _siblings(asset):
            if round_id:
                k = _alias.get((sym, int(round_id)), (sym, int(round_id)))
                shots = [_shots.get(k)]
                if shots[0] is None:      # RA: номер из потока ушёл на ±1 — соседний неразлоченный
                    shots = [sh for (a, r), sh in _shots.items()
                             if a == sym and abs(r - int(round_id)) == 1
                             and sh.get("kind", "round") == "round" and not sh["unlocked"]
                             and sh["t_star"] > now - 2]
                elif float(shots[0].get("t_star") or float("inf")) <= now - 2:
                    # SAL (04.11 03:02 cbBTC 13420): точный ключ — ПРОШЕДШИЙ раунд (номер из потока
                    # = запечатанный + 1, разлок с запечатанным номером попал в запись прошлого раунда).
                    # Соседний ±1 — только если блок разлока известен и лежит в его окне [ev_blk, N*).
                    _ub = _unlock_block(sym, now)
                    shots = shots + [sh for (a, r), sh in _shots.items()
                             if a == sym and abs(r - int(round_id)) == 1
                             and sh.get("kind", "round") == "round" and not sh["unlocked"]
                             and sh["t_star"] > now - 2
                             and _ub and sh.get("ev_block", 0) <= _ub < sh["n_star"]]
                    if len(shots) > 1:
                        _stats["unlock_stale_key"] = _stats.get("unlock_stale_key", 0) + 1
            else:
                shots = [sh for (a, _r), sh in _shots.items()
                         if a == sym and sh.get("kind", "round") == "round" and sh["t_star"] > now - 2]
            for shot in shots:
                if not shot or shot["unlocked"]:
                    continue
                shot["unlocked"] = True
                shot["unlocked_at"] = now             # BR13b: до или после момента отправки
                shot["unlock_src"] = source
                _stats["unlocked"] += 1
                notes.append(f"[SVR_SHOT] preempted {sym} round={shot['round']} N*={shot['n_star']} via={source}: "
                             f"разлок Atlas до cutoff (would_fire={len(shot['borrowers'])})")
                if not on:
                    continue
                for e in shot.get("live") or []:
                    if e.get("status") != "signed" or e.get("go"):
                        continue
                    if not fire:
                        e["nofire"] = True
                        drop.append(e)
                        nofire += 1
                        continue
                    if _atlas_took(e["borrower"]):
                        drop.append(e)
                        continue
                    e["go"] = True
                    e["t_unlock"] = now
                    e["unlock_src"] = source
                    go.append(e)
        if go:
            _stats["unlock_go"] = _stats.get("unlock_go", 0) + len(go)
        if drop:
            _stats["unlock_atlas_took"] = _stats.get("unlock_atlas_took", 0) + len(drop) - nofire
        if nofire:
            _stats["unlock_nofire"] = _stats.get("unlock_nofire", 0) + nofire
    go, meta_dead, meta_line = _meta_reorder(go)
    for e in go:
        if e.get("re_nonce") is not None:
            _resign(e)                    # MR: цель не из metacall — на младший nonce полосы
        _direct(e, "unlock")              # SEQ: из потока кадра — в секвенсер сразу, мимо loop
        _wake(e)
    for line in notes:
        print(line)
    for e in meta_dead:                   # MR: уже обнулены metacall — на старшие nonce, в путь отката
        if e.get("re_nonce") is not None:
            _resign(e)
    if meta_line:
        print(meta_line)
    drop = drop + meta_dead
    for e in drop:
        if e.get("nofire"):
            continue
        print(f"[SVR_SHOT] unlock drop {e['borrower'][:10]} nonce={e['nonce']}: Atlas ликвидировал "
              f"в транзакции разлока — остаток ведёт реактивный путь")
    if nofire:
        print(f"[SVR_SHOT] unlock nofire {asset} round={round_id}: {nofire} подписанных выстрелов не отправлены "
              f"(SVR_SHOT_UNLOCK_FIRE=0, N+2 после Denim) — откат; остаток раунда — пачка V6")
    if drop and not getattr(config, "SVR_SHOT_ABORT_TOPDOWN", False):
        for e in drop:
            if _release(e, "atlas_took"):
                with _lock:
                    _stats["live_aborted"] += 1
    if getattr(config, "SVR_SHOT_ABORT_TOPDOWN", False):
        _release_topdown("unlocked")
    _fill_gaps(drop, now, source)
    return go


def _fill_gaps(drop: list, now: float, source: str) -> None:
    """RA (18.10): цель взял Atlas, а nonce не откатить — над ним уже чужой выстрел полосы.
    Отправить сейчас (v5 вернёт MorphoSkipped), а не в t_send: 19:39 cbXRP nonce 40–42 ждали
    t_send 4 с, и выстрел cbDOGE (nonce 43, ушёл +109 мс после своего разлока) стоял за ними."""
    gap = []
    with _lock:
        for e in drop:
            if e.get("status") == "signed" and not e.get("go"):
                e["go"] = True
                e["gap"] = True
                e["t_unlock"] = now
                e["unlock_src"] = source
                gap.append(e)
        if gap:
            _stats["gap_fill"] = _stats.get("gap_fill", 0) + len(gap)
    for e in gap:
        _direct(e, "gap")
        _wake(e)
        print(f"[SVR_SHOT] gap fill {e['borrower'][:10]} nonce={e['nonce']} "
              f"op={e['operator'].address[:10]}: откат невозможен (выше занят) — отправляем сейчас")


def _twin_by_block(asset: str, ev_block: int, syms=None):
    """RA: shot раунда того же фида из того же блока (один transmit на фид в блок). Под _lock.

    SAL (04.11): двойник ищется среди ВСЕХ соседей агрегатора (tBTC+cbBTC читают 0xe5ec87a3) —
    поток заводил (tBTC, R+1), лог — (cbBTC, R) одного transmit'а: два shot'а, выстрелы в первом,
    разлок с номером R находил пустой второй (и двойной план V6 на тот же рынок)."""
    names = set(syms or ()) | {asset}
    for k, sh in _shots.items():
        if k[0] in names and sh.get("kind", "round") == "round" and sh.get("ev_block") == ev_block:
            return k
    return None


def _unlock_block(sym: str, now: float) -> int:
    """Блок разлока фида, увиденного во флешблоке за последние 5 с (scheduler отмечает до on_unlock); 0 — неизвестен."""
    try:
        from cache.price_cache import get_svr_unlock_landed
        e = get_svr_unlock_landed(sym, 5.0, now=now)
        return int(e[1]) if e else 0
    except Exception:
        return 0


def _atlas_took(borrower: str) -> bool:
    """Ликвидация цели уже во флешблоке (Atlas в транзакции разлока или кто-то раньше нас)."""
    try:
        from services.flashblocks_feed import is_preconf_liquidated
        return bool(is_preconf_liquidated(borrower))
    except Exception:
        return False


def _meta_reorder(go: list) -> tuple:
    """MR (02.11 17:47 JitoSOL round 5596): выстрелы раунда подписаны на одной полосе подряд по nonce,
    дорогие — младшими (0x1C137093 nonce 219–230). Atlas взял 8 дорогих в metacall разлока, 4 хвоста
    ($1.9) на nonce 227–230 могли лечь только за 8 пустыми → флешблок 6, 0xa8458A69 взял их в 5-м.
    Здесь: цели, которых нет в calldata metacall (flashblocks_feed.in_recent_metacall), получают младшие
    nonce своей полосы, цели из calldata — старшие и уходят в путь отката (снять с вершины / дозаполнить).
    Сама переподпись — _resign по одному прямо перед отправкой (подпись под нагрузкой раунда 18–100 мс).
    Возвращает (go в новом порядке, мёртвые — по убыванию nonce, строка для печати или "")."""
    if not go or not getattr(config, "SVR_SHOT_META_REORDER", True):
        return go, [], ""
    if any(e.get("operator") is None or "tx" not in e for e in go):
        return go, [], ""                 # подписаны до MR (без tx) — переподписать нечем
    try:
        from services.flashblocks_feed import in_recent_metacall
    except Exception:
        return go, [], ""
    hit = {id(e): in_recent_metacall(e["borrower"]) for e in go}
    if all(v is None for v in hit.values()):
        return go, [], ""                 # metacall не виден (разлок не из потока) — как было
    lanes: dict = {}
    for e in go:
        lanes.setdefault(e["operator"].address.lower(), []).append(e)
    out_live, out_dead, moved = [], [], 0
    with _lock:
        for lane in lanes.values():
            lane.sort(key=lambda x: x["nonce"])
            live = [x for x in lane if not hit[id(x)]]
            dead = [x for x in lane if hit[id(x)]]
            if not dead or any(x.get("t_direct") for x in lane):
                out_live.extend(lane)     # нечего переставлять / уже ушли
                continue
            nonces = [x["nonce"] for x in lane]
            for x, n in zip(live + dead, nonces):
                if x["nonce"] != n:
                    x["re_nonce"] = n
                    moved += 1
            for x in dead:
                x["go"] = False           # в путь отката: release сверху или gap fill
            out_live.extend(live)
            out_dead.extend(dead)
    out_dead.sort(key=lambda x: x.get("re_nonce", x["nonce"]), reverse=True)
    line = (f"[SVR_SHOT] meta_reorder live={len(out_live)} dead={len(out_dead)} moved={moved} "
            f"live_first=[{','.join(x['borrower'][:10] for x in out_live)}]") if out_dead else ""
    with _lock:
        _stats["meta_dead"] = _stats.get("meta_dead", 0) + len(out_dead)
        _stats["meta_moved"] = _stats.get("meta_moved", 0) + moved
    return out_live, out_dead, line


def _resign(e: dict) -> None:
    """MR: та же tx (calldata/газ/ставка) на новом nonce полосы. Под _lock: fire_at/_direct читают raw."""
    from cache import operator_pool as _op_pool
    from web3 import Web3
    n = e.pop("re_nonce", None)
    if n is None:
        return
    try:
        tx = dict(e["tx"], nonce=int(n))
        raw = bytes(e["operator"].sign_transaction(tx).raw_transaction)
    except Exception as ex:
        with _lock:
            e["status"] = "resign_error"
        print(f"[SVR_SHOT] ⚠ meta_reorder resign error {e['borrower'][:10]} nonce {e['nonce']}→{n}: "
              f"{type(ex).__name__}: {str(ex)[:100]} — nonce {n} полосы {e['operator'].address[:10]} пуст")
        return
    with _lock:
        e["tx"], e["raw_tx"], e["nonce"] = tx, raw, int(n)
        e["tx_hash"] = "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x")
    _op_pool.commit_spend(e["operator"].address, int(n),
                          int(tx["gas"]) * int(tx.get("maxFeePerGas", tx.get("gasPrice", 0))))


def _direct(e: dict, why: str) -> None:
    """SEQ: подписанный выстрел, который уходит по событию, — в секвенсер потоком seq_sender.
    Те же запреты, что у fire_at (kill switch / пауза), до отправки; ушедший так выстрел fire_at
    уже не откатывает (nonce занят tx в секвенсере), а доотправляет рассылкой."""
    import core.kill_switch as _ks
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL:
        return
    try:
        from services import seq_sender as _seq_sender
        with _lock:
            if e.get("status") != "signed":
                return
            if not _seq_sender.submit(e["raw_tx"], f"{why} {e['borrower'][:10]}",
                                      lane=getattr(e.get("operator"), "address", "") or ""):
                return
            e["t_direct"] = time.time()
        try:                               # FBLAT: от кадра потока до выстрела в секвенсер
            from services import flashblocks_feed as _fb
            _fb.note_direct(_fb.frame_recv_time(), e["t_direct"], e.get("tx_hash") or "")
        except Exception:
            pass
    except Exception:
        pass


def _wake(e: dict) -> None:
    """Разбудить корутину fire_at выстрела (она ждёт событие до t_send)."""
    from workers import sniper_broadcast as _sb
    ev, loop = e.get("wake"), _sb._hot_loop
    if ev is None or loop is None:
        return
    try:
        loop.call_soon_threadsafe(ev.set)
    except Exception:                     # loop закрыт — fire_at проснётся в t_send сам
        pass


def held_operator_addresses() -> set:
    """BR15a: полосы (lower), на которых висят подписанные, ещё не ушедшие выстрелы раунда.

    Снайпер, взявший nonce над таким выстрелом, оказывается за ним: выстрел уйдёт только в
    свой t_send (до ~10 с), а при разлоке Atlas он откатывается — и чужая tx застревает за
    дырой (08.10 04:21: бэкраны 0x67f3/0xF1ab на nonce 3/4 над откатанным 2 не попали в цепь)."""
    with _lock:
        return {e["operator"].address.lower()
                for sh in _shots.values() for e in (sh.get("live") or [])
                if e.get("status") == "signed"}


def _release_topdown(why: str) -> list:
    """BR12 (F15): откатить все подписанные, ещё не ушедшие выстрелы разлоченных раундов —
    по каждой полосе сверху вниз по nonce. 07.10 02:01: cbDOGE (nonce 15) отменялся в свой
    t_send раньше cbXRP (nonce 16, тоже разлочен) → «подпёрт» → ушёл вхолостую, а через миг
    16 откатили. Выстрел живого раунда сверху не трогаем — ниже него откат невозможен."""
    released = []
    with _lock:
        ents = [e for sh in _shots.values() if sh.get("unlocked")
                for e in (sh.get("live") or [])
                if e.get("status") == "signed" and not e.get("go")]   # BR20a: уходящие по разлоку
        ents.sort(key=lambda e: (e["operator"].address, -int(e["nonce"])))
        for e in ents:
            if _release(e, why):
                _stats["live_aborted"] += 1
                _stats["topdown_released"] = _stats.get("topdown_released", 0) + 1
                released.append(e)
    for e in released:
        print(f"[SVR_SHOT] live abort {why} {e['borrower'][:10]} nonce={e['nonce']} "
              f"op={e['operator'].address[:10]} откатан (сверху вниз)")
    return released


def _release_round_topdown(key, why: str) -> list:
    """BR20a: раунд без разлока (no_unlock) — откатить его подписанные выстрелы сверху вниз по
    nonce каждой полосы, а не каждый в своей корутине (порядок корутин случаен → «подпёрт»)."""
    released = []
    with _lock:
        sh = _shots.get(key)
        ents = [e for e in ((sh or {}).get("live") or [])
                if e.get("status") == "signed" and not e.get("go")]
        ents.sort(key=lambda e: (e["operator"].address, -int(e["nonce"])))
        for e in ents:
            if _release(e, why):
                _stats["live_aborted"] += 1
                _stats[why] = _stats.get(why, 0) + 1
                released.append(e)
    for e in released:
        print(f"[SVR_SHOT] live abort {why} {e['borrower'][:10]} nonce={e['nonce']} "
              f"op={e['operator'].address[:10]} откатан")
    return released


def _release_took_topdown(why: str = "atlas_took") -> list:
    """ATD (04.11): цели, взятые чужими во флешблоке, — откатить сверху вниз по nonce каждой полосы
    все такие подписанные выстрелы сразу, а не каждый в своём таймере. 04.11 03:02 cbBTC 13419 (путь 1
    без разлока): 12 целей на nonce 232–243 взяты в N*-1, таймеры шли вразнобой (238, 243, 240, …) →
    откатились 3, 9 ушли вхолостую (MorphoSkipped, газ ≈$0.27, пустые tx перед следующими на полосе)."""
    released = []
    with _lock:
        ents = [e for sh in _shots.values() for e in (sh.get("live") or [])
                if e.get("status") == "signed" and not e.get("go") and not e.get("t_direct")
                and _atlas_took(e["borrower"])]
        ents.sort(key=lambda e: (e["operator"].address, -int(e["nonce"])))
        for e in ents:
            if _release(e, why):
                _stats["live_aborted"] += 1
                _stats["took_topdown"] = _stats.get("took_topdown", 0) + 1
                released.append(e)
    for e in released:
        print(f"[SVR_SHOT] live abort {why} {e['borrower'][:10]} nonce={e['nonce']} "
              f"op={e['operator'].address[:10]} откатан (сверху вниз)")
    return released


def _race_tip_floor(fees: dict, est: float, exp_gas: int, gas_limit: int, bal: int,
                    tip_cap_wei: int | None) -> dict:
    """BR20a/b: пол ставки над бэкранерами (порядок во флешблоке — по priority fee). Ставится,
    только если стоит ≤ SVR_UNLOCK_TIP_MAX_PCT оценки по ожидаемому газу, не выше потолка
    совместного плана и если баланс выдерживает gasLimit × maxFee.
    RT (25.10): SVR_RACE_TIP_PCT > 0 — вместо пола ставка = эта доля оценки на ожидаемый газ, а не
    влезает в баланс — столько, сколько он держит (раньше — откат к 15%-ставке)."""
    if float(getattr(config, "SVR_RACE_TIP_PCT", 0.0) or 0.0) > 0:
        return _race_tip_pct(fees, est, exp_gas, gas_limit, bal, tip_cap_wei)
    floor = int(float(getattr(config, "SVR_UNLOCK_TIP_MIN_GWEI", 0.0) or 0.0) * 1e9)
    tip = int(fees.get("maxPriorityFeePerGas", 0))
    if tip_cap_wei:
        floor = min(floor, int(tip_cap_wei))
    if floor <= tip:
        return fees
    try:
        from cache.price_cache import get_price as _gp
        eth = float(_gp("WETH") or 0.0)
    except Exception:
        eth = 0.0
    if eth <= 0 or est <= 0:
        return fees
    cost = floor * max(1, int(exp_gas)) / 1e18 * eth
    if cost > float(getattr(config, "SVR_UNLOCK_TIP_MAX_PCT", 0.35)) * est:
        return fees
    max_fee = int(fees.get("maxFeePerGas", 0)) - tip + floor
    if bal > 0 and gas_limit * max_fee > _lane_budget(bal):
        return fees
    return {**fees, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": floor}


def _lane_budget(bal: int) -> int:
    """BL (29.10): сколько баланса полосы можно зарезервировать под gasLimit × maxFee. Узел OP Stack
    резервирует сверху ещё L1-комиссию: при 100% баланса 01:49/02:06 cbADA ($233/$107) все узлы ответили
    insufficient funds. Доля — та же GAS_BALANCE_RESERVE_PCT, что в gas_cache.clamp_fee_to_balance."""
    pct = float(getattr(config, "GAS_BALANCE_RESERVE_PCT", 0.95))
    return int(bal * max(0.0, min(1.0, pct)))


def _skip_loss_cap(fees: dict, bal: int) -> dict:
    """BL (29.10): проигрыш гонки (MorphoSkipped, ~75–90k газа — цель взял Atlas или бэкранер) стоит
    tip × газ выхода. С RT ставка 8–10 gwei → $1–2 за проигрыш; серия раундов Atlas в пролив выжгла бы
    полосу. Ставка урезается так, чтобы проигрыш был ≤ SVR_SKIP_LOSS_MAX_PCT баланса полосы. 0 — выкл."""
    pct = float(getattr(config, "SVR_SKIP_LOSS_MAX_PCT", 0.0) or 0.0)
    if pct <= 0 or bal <= 0 or "maxPriorityFeePerGas" not in fees:
        return fees
    tip = int(fees["maxPriorityFeePerGas"])
    floor = int(getattr(config, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
    cap = max(floor, int(pct * bal / max(1, int(getattr(config, "SVR_SKIP_GAS", 90_000)))))
    if tip <= cap:
        return fees
    with _lock:
        _stats["skip_loss_capped"] = _stats.get("skip_loss_capped", 0) + 1
    return {**fees, "maxFeePerGas": int(fees.get("maxFeePerGas", 0)) - tip + cap,
            "maxPriorityFeePerGas": cap, "_capped_from": tip}


def _tail_tip_wei() -> int:
    """P4 (30.10): хвостовой режим выстрела на разлок — фиксированные низкие чаевые вместо гонки (0 — выкл.).
    Пролив 30.10: головы кадра за разлоком берут топ раунда с 30–144 gwei (резерв 0.1–0.2 ETH, полос нет),
    а хвост раунда — `0x659b3edf`, 103 ликвидации ≈ $7k с tip 0.06–0.1 gwei; проигрыш при 0.15 gwei ≈ $0.02."""
    return int(float(getattr(config, "SVR_UNLOCK_TAIL_TIP_GWEI", 0.0) or 0.0) * 1e9)


def _round_cands(shot: dict) -> list:
    """Цели раунда Dual к подписи. P4: в хвостовом режиме верх раунда (SVR_UNLOCK_TAIL_SKIP_TOP по призу)
    пропускается — 30.10 ранги 1–2 из 130 раз 122 взял Atlas в tx разлока, не-Atlas — 0."""
    cands = shot["cands"]
    if shot.get("kind") != "transmit" and _tail_tip_wei() > 0:
        cands = cands[max(0, int(getattr(config, "SVR_UNLOCK_TAIL_SKIP_TOP", 0) or 0)):]
    return cands


def _tail_fees(fees: dict, tail: int) -> dict:
    """P4: чаевые = tail (maxFee сдвигается на ту же разницу)."""
    tip = int(fees["maxPriorityFeePerGas"])
    return {**fees, "maxFeePerGas": int(fees.get("maxFeePerGas", 0)) - tip + tail,
            "maxPriorityFeePerGas": tail}


# ── DN (04.11): путь 1 после Denim ───────────────────────────────────────────
# Denim: разлок виден только в запечатанном блоке N, реакция садится не раньше N+2 (E1 Sepolia: +1 = 0%) —
# у всех реактивных, порядок внутри блока строго по tip (E2/E3). Хвост раунда за Atlas — аукцион tip в N+2,
# а не «первый во флешблоке». 04.11 места 8–19 взяли пачки с tip 4.5–14 gwei, наши 0.15 проиграли бы всегда.

def _denim_shot(shot: dict) -> bool:
    """Раунд целиком в эпохе Denim, и цепь Denim подтвердила (до подтверждения — поведение как было)."""
    try:
        return _bt.denim_on() and int(shot.get("n_star") or 0) >= _bt.denim_block()
    except Exception:
        return False


def _denim_tail_race(shot: dict) -> bool:
    return bool(getattr(config, "SVR_DENIM_TAIL_RACE", True)) and shot.get("kind") != "transmit" \
        and _denim_shot(shot)


def _denim_tail_fees(fees: dict, est: float, exp_gas: int, gas_limit: int, bal: int,
                     tip_cap_wei: int | None, tail: int) -> dict:
    """DN: хвост после Denim — ставка гонки RT (SVR_DENIM_TAIL_TIP_PCT оценки на ожидаемый газ, в бюджет полосы BL),
    фикс. потолок SVR_DENIM_TAIL_TIP_MAX_GWEI (0 — нет, PCT 05.11), проигрыш ≤ SVR_SKIP_LOSS_MAX_PCT баланса, пол — прежний хвостовой tail."""
    # PCT (05.11, С7): фикс. потолок по умолчанию снят (0) — ставка только долей оценки; держат её бюджет полосы,
    # потолок проигрыша BL и общий GAS_TIP_MAX_WEI. 04.11 cbBTC без разлока: голову блока брали с 16% приза.
    cap_g = float(getattr(config, "SVR_DENIM_TAIL_TIP_MAX_GWEI", 0.0) or 0.0)
    cap = int(cap_g * 1e9) if cap_g > 0 else None
    if tip_cap_wei:
        cap = min(cap, int(tip_cap_wei)) if cap else int(tip_cap_wei)
    f = _race_tip_pct(fees, est, exp_gas, gas_limit, bal, cap,
                      pct=float(getattr(config, "SVR_DENIM_TAIL_TIP_PCT", 0.20) or 0.0))
    f = _skip_loss_cap(f, bal)
    tip = int(f["maxPriorityFeePerGas"])
    want = max(int(tail), min(tip, cap) if cap else tip)
    with _lock:
        _stats["denim_tail_race"] = _stats.get("denim_tail_race", 0) + 1
    return _tail_fees(f, want)


def _nstar_no_unlock(shot: dict | None) -> bool:
    """DN (решение владельца 04.11 — «после Denim»): раунд без разлока Atlas к t_send — не откат, а отправка
    в N* (цена применится по cutoff). 04.11 03:00 три раунда cbBTC без разлока — $44.7k не-Atlas, места 8–19
    взяли пачки с tip 4.5–14 gwei; 17 дн. откатов no_unlock: 38 из 51 целей взяли не-Atlas ($2.09k)."""
    return bool(shot) and bool(getattr(config, "SVR_NO_UNLOCK_NSTAR", False)) \
        and shot.get("kind", "round") == "round" and _denim_shot(shot)


# RT (25.10, AERO 0xcEEA5c19 11:29): голову кадра k+1 за transmit взяли с tip 4.61 gwei, наш — 0.64:
# 15% оценки на газ плана (1.24 gwei) и резерв узла gasLimit × maxFee при 0.0012 ETH на операторе
# (≤0.67 gwei); пол 1.5 gwei в баланс не влез → откат к 0.64. Головы k+1 в BR21 — 1–25 gwei.
def _race_tip_pct(fees: dict, est: float, exp_gas: int, gas_limit: int, bal: int,
                  tip_cap_wei: int | None, pct: float | None = None) -> dict:
    tip = int(fees.get("maxPriorityFeePerGas", 0))
    try:
        from cache.price_cache import get_price as _gp
        eth = float(_gp("WETH") or 0.0)
    except Exception:
        eth = 0.0
    if eth <= 0 or est <= 0:
        return fees
    if pct is None:
        pct = float(getattr(config, "SVR_RACE_TIP_PCT", 0.0) or 0.0)
    want = int(pct * est / eth * 1e18 / max(1, int(exp_gas)))
    want = min(want, int(getattr(config, "GAS_TIP_MAX_WEI", 300 * 10 ** 9)))
    if tip_cap_wei:
        want = min(want, int(tip_cap_wei))
    base_part = int(fees.get("maxFeePerGas", 0)) - tip           # baseFee с запасом под maxFee
    if bal > 0:
        want = min(want, _lane_budget(bal) // max(1, int(gas_limit)) - base_part)
    if want <= tip:
        return fees
    return {**fees, "maxFeePerGas": base_part + want, "maxPriorityFeePerGas": want}


# ── B4b: боевой выстрел ──────────────────────────────────────────────────────

def _timer_enabled() -> bool:
    return bool(getattr(config, "SVR_SHOT_LIVE", False))


def _unlock_enabled() -> bool:
    """BR20a: подписанный выстрел уходит по разлоку Atlas из ленты."""
    return bool(getattr(config, "SVR_SHOT_ON_UNLOCK", False))


def _live_enabled() -> bool:
    return (_timer_enabled() or _unlock_enabled()) and config.morpho_v5_active()


def transmit_enabled() -> bool:
    """BR20b: выстрел по transmit фида без SVR."""
    return bool(getattr(config, "SVR_TRANSMIT_SHOT", False)) and config.morpho_v5_active()


def enabled() -> bool:
    """Модуль работает: тень (B4a) или боевой режим (B4b) — для вызывающих."""
    return bool(getattr(config, "SVR_SHOT_SHADOW", False)) or _live_enabled()


def _skip(reason: str, detail: str = "") -> None:
    with _lock:
        _live_skips[reason] = _live_skips.get(reason, 0) + 1
    if detail:
        print(f"[SVR_SHOT] live skip {reason}: {detail}")


def _submit_prep(key) -> None:
    global _prep_pool
    with _prep_pool_lock:
        if _prep_pool is None:
            _prep_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="svr_shot")
    _prep_pool.submit(_arm_live_safe, key)


def _arm_live_safe(key) -> None:
    try:
        arm_live(key)
    except Exception as e:
        _skip("prep_error", f"{key}: {type(e).__name__}: {str(e)[:120]}")


def applied_answer(asset: str) -> tuple[int, int] | None:
    """(aggregator round, answer) той цены, которую фид отдаёт СЕЙЧАС — её и читает оракул
    Morpho через latestRoundData(). До cutoff DualAggregator отдаёт прошлый раунд.
    SVR_SHOT_FAST_PREP (PR2132-A) — все SVR-узлы сразу, первый ответ без ошибки."""
    feed = (getattr(config, "CHAINLINK_FEEDS", {}) or {}).get(asset)
    if not feed:
        return None
    params = [{"to": feed, "data": _LATEST_ROUND_SELECTOR}, "latest"]
    res = _rpc_race("eth_call", params) if _fast_prep() else _rpc("eth_call", params)
    raw = bytes.fromhex((res or "0x")[2:])
    if len(raw) < 64:
        return None
    rid = int.from_bytes(raw[0:32], "big") & ((1 << 64) - 1)   # прокси: phaseId<<64 | round
    ans = int.from_bytes(raw[32:64], "big", signed=True)
    return rid, ans


def round_state(state: dict, record: dict, syms, ratio: float) -> dict | None:
    """Свежее ончейн-состояние позиции → состояние в N*: oracle.price() рынка и HF
    масштабируются на r^e, где e — степень фида раунда в САМОМ оракуле рынка (+1 база,
    −1 котировка, feed_exponent). HF линеен по цене.
    None — оракул фид не читает / фид сокращается (курс не меняется) или судить нечем."""
    if ratio <= 0:
        return None
    e = feed_exponent(record.get("oracle"), syms)
    if not e:
        return None
    op = int(state.get("oracle_price", 0) or 0)
    hf = float(state.get("hf", 0.0) or 0.0)
    if op <= 0 or hf <= 0:
        return None
    k = ratio ** e
    out = dict(state)
    out["oracle_price"] = int(op * k)
    out["hf"] = hf * k
    out["round_ratio"] = k
    return out


def _lanes(adapter) -> list:
    """Кошельки Morpho по убыванию баланса (как MORPHO_LANE_BY_BALANCE): крупнейший приз
    раунда подписывает самый богатый оператор."""
    from cache import operator_pool as _op_pool
    pool = [a for a in adapter.pool_operators if _op_pool.is_registered(a)]
    pool = _op_pool.fit_lanes(pool)   # BR4 (G1): пустые кошельки — мимо (LANE_BALANCE_FIT)
    return sorted(pool, key=lambda a: -_op_pool.free_balance_wei(a.address))   # LC (29.10)


def arm_live(key) -> list:
    """Подготовка боевых выстрелов раунда. Возвращает список подписанных (для тестов)."""
    with _lock:
        shot = _shots.get(key)
    if not shot or shot["unlocked"] or not _live_enabled():
        return []
    t_send = shot["t_star"] + send_offset(shot["n_star"])
    min_prep = float(getattr(config, "SVR_SHOT_MIN_PREP_SEC", 0.3))
    if t_send - time.time() < min_prep:
        _skip("too_late", f"{shot['asset']} round={shot['round']} "
                          f"t_send через {t_send - time.time():.2f}s")
        return []
    from workers import sniper_broadcast as _sb
    if _sb._hot_loop is None:
        _skip("no_hot_loop", "broadcast loop не поднят")
        return []
    # PR2132-A: шаги подготовки раунда — строка `[SVR_SHOT] prep_steps` в обоих состояниях флага
    steps = {"queue": (time.time() - shot.get("planned_at", time.time())) * 1000.0}
    if _fast_prep():
        return _arm_fast(shot, t_send, steps)
    _t = time.time()
    applied = applied_answer(shot["asset"])
    steps["feed"] = (time.time() - _t) * 1000.0
    if not applied or applied[1] <= 0:
        _skip("feed_read", f"{shot['asset']} latestRoundData не прочитан")
        _prep_steps_log(shot, steps, 0, "feed_read")
        return []
    if applied[0] >= shot["round"]:
        _skip("already_applied", f"{shot['asset']} round={shot['round']} уже отдаётся фидом "
                                 f"(разлок) — ведёт реактивный путь")
        _prep_steps_log(shot, steps, 0, "already_applied")
        return []
    ratio = shot["price"] / (applied[1] / config.chainlink_scale(shot["asset"]))
    with _lock:
        _stats["live_rounds"] += 1
    _t = time.time()
    try:
        from services import v5_pool_state as _pools
        _pools.refresh_once()                   # пулы — на момент подписи, не до 20 с
    except Exception as e:
        _skip("pools_refresh", f"{type(e).__name__}: {str(e)[:80]}")
    steps["pools"] = (time.time() - _t) * 1000.0
    return _arm_targets(shot, ratio, t_send, steps)


def _arm_targets(shot: dict, ratio, t_send: float, steps: dict, before_sign=None) -> list:
    """Полосы → confirm и подпись целей раунда (совместно или по одной). ratio — число или
    вызываемое (PR2132-A: курс раунда дочитывается параллельно с confirm)."""
    from core.adapters import registry as _reg
    adapter = _reg.get_adapter("morpho")
    lanes = _lanes(adapter)
    if not lanes:
        _skip("no_operator", "нет зарегистрированных кошельков Morpho")
        _prep_steps_log(shot, steps, 0, "no_operator")
        return []
    if bool(getattr(config, "SVR_SHOT_JOINT", False)):
        out = _arm_joint(shot, adapter, lanes, ratio, t_send, steps=steps, before_sign=before_sign)
        _prep_steps_log(shot, steps, len(out))
        return out
    out = []
    top = int(getattr(config, "SVR_SHOT_LIVE_MAX", 3))
    _t = time.time()
    if before_sign is not None:
        before_sign()
    for borrower, _prize in _round_cands(shot)[:top]:
        try:
            e = _prepare_one(shot, borrower, adapter, lanes[len(out) % len(lanes)], ratio, t_send)
        except Exception as ex:          # план/calldata fail-closed — следующий кандидат
            _skip("prep_error", f"{borrower[:10]} {type(ex).__name__}: {str(ex)[:100]}")
            e = None
        if e:
            out.append(e)
    steps["confirm_sign"] = (time.time() - _t) * 1000.0
    _prep_steps_log(shot, steps, len(out))
    _joint_report(shot, adapter, out, top, mode="off")
    return out


def _fast_prep() -> bool:
    return bool(getattr(config, "SVR_SHOT_FAST_PREP", False))


_io_pool_ref: list = []


def _io_pool() -> ThreadPoolExecutor:
    """PR2132-A: чтение фида и пулов подготовки — свой пул, не очередь за прогревом оракулов."""
    with _prep_pool_lock:
        if not _io_pool_ref:
            _io_pool_ref.append(ThreadPoolExecutor(max_workers=4, thread_name_prefix="svr_prep_io"))
    return _io_pool_ref[0]


def _arm_fast(shot: dict, t_send: float, steps: dict) -> list:
    """PR2132-A (пролив 17.10 21:32/21:38): latestRoundData и пулы v5 — параллельно с confirm целей.
    Было последовательно: фид (узел в 429/таймауте до 4 с на узел) → refresh_once пулов (таймаут
    чтения 8 с) → confirm; раунды cbXRP 23/32 цели готовились ~5 с, Atlas разлочил через 3.0–3.7 с.
    Курс раунда нужен confirm'у только ПОСЛЕ ончейн-чтения позиции, пулы — только подписи.
    Пулы читаются, лишь если снимок воркера старше SVR_SHOT_POOLS_FRESH_SEC; подпись ждёт их
    не дольше SVR_SHOT_POOLS_WAIT_MS от начала подготовки, дальше — на снимке воркера
    (get_state сам отсекает старше MORPHO_V5_POOL_STATE_MAX_AGE_SEC)."""
    from services import v5_pool_state as _pools
    t0 = time.time()
    ex = _io_pool()

    def _feed():
        t = time.time()
        try:
            return applied_answer(shot["asset"])
        finally:
            steps["feed"] = (time.time() - t) * 1000.0

    def _refresh():
        t = time.time()
        try:
            _pools.refresh_once()
        except Exception as e:
            _skip("pools_refresh", f"{type(e).__name__}: {str(e)[:80]}")
        finally:
            steps["pools"] = (time.time() - t) * 1000.0

    feed_f = ex.submit(_feed)
    age = _pools.state_age()
    fresh = float(getattr(config, "SVR_SHOT_POOLS_FRESH_SEC", 5.0))
    pools_f = None
    if age is None or age > fresh:
        pools_f = ex.submit(_refresh)
    else:
        steps["pools_age"] = age * 1000.0
    verdict: list = []                      # [ratio | None] — один раз на раунд
    vlock = threading.Lock()

    def ratio():
        with vlock:
            if verdict:
                return verdict[0]
            try:
                applied = feed_f.result()
            except Exception:
                applied = None
            r = None
            if not applied or applied[1] <= 0:
                _skip("feed_read", f"{shot['asset']} latestRoundData не прочитан")
            elif applied[0] >= shot["round"]:
                _skip("already_applied", f"{shot['asset']} round={shot['round']} уже отдаётся фидом "
                                         f"(разлок) — ведёт реактивный путь")
            else:
                r = shot["price"] / (applied[1] / config.chainlink_scale(shot["asset"]))
                with _lock:
                    _stats["live_rounds"] += 1
            verdict.append(r)
            return r

    def before_sign():
        if pools_f is None:
            return
        wait = float(getattr(config, "SVR_SHOT_POOLS_WAIT_MS", 1000.0)) / 1000.0
        try:
            pools_f.result(timeout=max(0.0, t0 + wait - time.time()))
        except Exception:
            steps["pools"] = -1.0           # не дождались: подпись на снимке воркера, чтение идёт фоном
    return _arm_targets(shot, ratio, t_send, steps, before_sign=before_sign)


def _prep_steps_log(shot: dict, steps: dict, signed: int, why: str = "") -> None:
    """PR2132-A: где ушло время подготовки раунда (мс). queue — от раунда до старта подготовки,
    feed — latestRoundData, pools — refresh_once (−1 — не дождались, pools_age — взят снимок
    воркера), confirm — ончейн-чтение целей, sign — план+подпись, total — от раунда."""
    parts = " ".join(f"{k}={v:.0f}" for k, v in steps.items())
    total = (time.time() - shot.get("planned_at", time.time())) * 1000.0
    print(f"[SVR_SHOT] prep_steps {shot['asset']} round={shot['round']} cands={len(shot.get('cands') or [])} "
          f"signed={signed} {parts} total={total:.0f}ms fast={'on' if _fast_prep() else 'off'}"
          f"{f' stop={why}' if why else ''}")


def _min_profit() -> float:
    return max(float(getattr(config, "MORPHO_MIN_PROFIT_USD", 3.0)),
               float(getattr(config, "MIN_PROFIT_USD", 0.0) or 0.0))


def _confirm_one(shot: dict, borrower: str, ratio: float) -> tuple | None:
    """Свежее ончейн-состояние цели и оно же в N* (r^e) → (record, state, st) или None (skip учтён)."""
    from cache import morpho_record_cache as _rec
    from cache.execution_state import is_executing
    from workers import morpho_gate as _gate

    record = _rec.get(borrower)
    if not record or is_executing(borrower):
        _skip("busy_or_no_record")
        return None
    e = feed_exponent(record.get("oracle"), shot["syms"])
    if e is None:
        _skip("oracle_feeds_read", f"{borrower[:10]} оракул {str(record.get('oracle'))[:10]}")
        return None
    if e == 0:
        _skip("feed_not_in_oracle", f"{borrower[:10]} {record.get('collateral_symbol')}/"
                                    f"{record.get('debt_symbol')} оракул "
                                    f"{str(record.get('oracle'))[:10]} не читает {shot['asset']}")
        return None
    res = _gate._confirm_sync(borrower, record)
    if callable(ratio):                       # PR2132-A: курс раунда читался параллельно с confirm
        ratio = ratio()
        if ratio is None:
            return None                       # skip feed_read / already_applied учтён один раз
    verdict, state = res[0], (res[2] if len(res) > 2 else None)
    if verdict is None or not isinstance(state, dict):
        # F18: False без state — позиция закрыта, это не сбой узла.
        _skip("position_closed" if verdict is False else "confirm_rpc",
              f"{borrower[:10]} src={res[3] if len(res) > 3 else ''}")
        return None
    if verdict is True:
        _skip("already_liquidatable", f"{borrower[:10]} — ведёт реактивный путь")
        return None
    st = round_state(state, record, shot["syms"], ratio)
    if st is None:
        _skip("no_round_state")
        return None
    # F17 (BR0 §5.12): гейт реактивного пути держит полосу 0.9997 (K2 Арбитрума: цена движка ≠ цена
    # оракула), а HF раунда здесь — по точной цене раунда оракула рынка; скан (SVR_SHOT_HF_MAX) и
    # подпись расходились: 07.10 0x23Ab1FA5 hf_round=0.9998 «выстрелили бы» → skip. Ложное
    # «ликвидируема» стоит предпроверки v5 (MorphoSkipped ~90k газа).
    hf_max = float(getattr(config, "SVR_SHOT_HF_MAX", 1.0))
    exact = bool(getattr(config, "SVR_SHOT_HF_EXACT", False))
    if _gate._HF_EXEC_THRESHOLD <= st["hf"] < hf_max:
        with _lock:
            _stats["hf_band"] = _stats.get("hf_band", 0) + 1
        print(f"[SVR_SHOT] hf_band {'kept' if exact else 'would_keep'} {borrower[:10]} "
              f"hf_round={st['hf']:.5f} band=[{_gate._HF_EXEC_THRESHOLD}; {hf_max}) flag={'on' if exact else 'off'}")
    if st["hf"] >= (hf_max if exact else _gate._HF_EXEC_THRESHOLD):
        _skip("hf_round_ge_1", f"{borrower[:10]} hf_onchain={state['hf']:.4f} "
                               f"→ hf_round={st['hf']:.4f}")
        with _lock:
            shot.setdefault("hf_ok", set()).add(borrower.lower())   # TGM: цепь сказала «не ликвидируема»
        return None
    return record, state, st


def _prepare_one(shot: dict, borrower: str, adapter, operator, ratio: float,
                 t_send: float) -> dict | None:
    c = _confirm_one(shot, borrower, ratio)
    if c is None:
        return None
    record, state, st = c
    return _sign_one(shot, borrower, record, state, st, adapter, operator, t_send)


class _PrepTimer:
    """PT (15.10): шаги подготовки выстрела — wall и CPU этого потока. wall − cpu = ожидание (GIL, локи);
    на 15.10 подпись 4 целей заняла 203 мс при ~10–15 мс вычислений на цель в изоляции (замер на проде)."""
    __slots__ = ("t0", "c0", "t", "c", "steps")

    def __init__(self):
        self.t0 = self.t = time.perf_counter()
        self.c0 = self.c = time.thread_time()
        self.steps = []

    def mark(self, name: str) -> None:
        t, c = time.perf_counter(), time.thread_time()
        self.steps.append((name, (t - self.t) * 1000.0, (c - self.c) * 1000.0))
        self.t, self.c = t, c

    def summary(self) -> dict:
        return {"wall": (self.t - self.t0) * 1000.0, "cpu": (self.c - self.c0) * 1000.0,
                "steps": {n: round(w, 1) for n, w, _c in self.steps}}

    def line(self) -> str:
        s = self.summary()
        return (f"{s['wall']:.0f}/{s['cpu']:.0f}ms[" +
                "|".join(f"{n}{w:.0f}" for n, w, _c in self.steps) + "]")


def _items_line(out: list) -> str:
    """PT: по целям раунда «цель_целиком/подготовка_wall/cpu мс»."""
    parts = []
    for e in out:
        p = e.get("prep") or {}
        parts.append(f"{e.get('item_ms', 0):.0f}/{p.get('wall', 0):.0f}/{p.get('cpu', 0):.0f}")
    return ",".join(parts) or "—"


def _sign_one(shot: dict, borrower: str, record: dict, state: dict, st: dict, adapter, operator,
              t_send: float, *, plan: dict | None = None, balance_wei: int | None = None,
              tip_cap_wei: int | None = None) -> dict | None:
    """План (если не дан), calldata, ставка, nonce, ПОДПИСЬ и постановка отправки в ts(N*)+offset.
    balance_wei / tip_cap_wei — совместный режим (BR9d): свободный остаток полосы после выстрелов
    раунда на ней же и потолок чаевых = чаевые предыдущего выстрела плана; не хватает остатка на
    подпись — skip `lane_funds` (узел резервирует gasLimit × maxFee по всем tx отправителя)."""
    from cache import operator_pool as _op_pool
    from cache.execution_state import clear_execution, try_claim
    from cache.gas_cache import get_fire_fee_params_wei
    from workers import morpho_gate as _gate

    _pt = _PrepTimer()                    # PT (15.10): wall/CPU по шагам подготовки — в строку live signed
    if plan is None:
        plan = adapter.plan_liquidation(record, st)
    _pt.mark("plan")
    est = adapter.estimate_net_profit_usd(record, plan)
    _pt.mark("est")
    if est < _min_profit():
        _skip("low_profit", f"{borrower[:10]} est=${est:.2f}")
        return None
    calldata = adapter.build_liquidation(record, borrower, st, plan)
    _pt.mark("build")
    if time.time() > t_send - 0.05:
        _skip("too_late", f"{borrower[:10]} подготовка не успела к t_send")
        return None
    if not try_claim(borrower):
        _skip("claimed")
        return None
    nonce = _op_pool.allocate_nonce_for(operator)
    _pt.mark("nonce")
    if nonce < 0:
        clear_execution(borrower)
        _skip("no_nonce")
        return None
    try:
        gas_limit, exp_gas = _gate.v5_gas_for_plan(plan)
        # LC (29.10): свободный остаток — за вычетом ещё не севших tx полосы из других раундов/путей
        bal = _op_pool.free_balance_wei(operator.address) if balance_wei is None else balance_wei
        fees = get_fire_fee_params_wei(
            config.GAS_MULTIPLIER_ATTACK, est_profit_usd=est, gas_limit=gas_limit,
            balance_wei=bal, race=True, tip_cap_wei=tip_cap_wei, expected_gas=exp_gas)
        _tail = _tail_tip_wei() if shot.get("kind") != "transmit" else 0
        if _tail > 0 and "maxPriorityFeePerGas" in fees and _denim_tail_race(shot):
            fees = _denim_tail_fees(fees, est, exp_gas or gas_limit, gas_limit, bal, tip_cap_wei, _tail)  # DN
        elif _tail > 0 and "maxPriorityFeePerGas" in fees:
            fees = _tail_fees(fees, _tail)                 # P4: хвост раунда, без гонки за голову
        elif (_unlock_enabled() or shot.get("kind") == "transmit") and "maxPriorityFeePerGas" in fees:
            fees = _race_tip_floor(fees, est, exp_gas or gas_limit, gas_limit, bal, tip_cap_wei)
            fees = _skip_loss_cap(fees, bal)
        capped_from = fees.pop("_capped_from", None)
        # LC: и вне совместного режима — неоплатная tx встаёт в пул узла и держит nonce полосы
        if bal > 0 and "maxFeePerGas" in fees \
                and gas_limit * int(fees["maxFeePerGas"]) > bal:
            _op_pool.reset_nonce_for(operator, nonce)
            clear_execution(borrower)
            _skip("lane_funds", f"{borrower[:10]} op={operator.address[:10]} "
                                f"free={bal / 1e18:.5f}ETH")
            return None
        tx = {"to": adapter.contract_address, "data": calldata, "gas": gas_limit,
              "nonce": nonce, "chainId": config.CHAIN_ID, **fees}
        if "maxFeePerGas" in fees:
            tx["type"] = 2
        _pt.mark("fee")
        raw_tx = bytes(operator.sign_transaction(tx).raw_transaction)
        _pt.mark("sign")
        _op_pool.commit_spend(operator.address, nonce,
                              gas_limit * int(fees.get("maxFeePerGas", fees.get("gasPrice", 0))))
    except Exception as e:
        _op_pool.reset_nonce_for(operator, nonce)
        clear_execution(borrower)
        _skip("sign_error", f"{borrower[:10]} {type(e).__name__}: {str(e)[:80]}")
        return None
    from web3 import Web3
    tip = fees.get("maxPriorityFeePerGas", fees.get("gasPrice", 0))
    e = {"borrower": borrower, "record": record, "operator": operator, "nonce": nonce,
         "raw_tx": raw_tx, "tx_hash": "0x" + Web3.keccak(primitive=raw_tx).hex().removeprefix("0x"),
         "t_send": t_send, "t_signed": time.time(), "est": est, "hf_round": st["hf"],
         "hf_onchain": float(state["hf"]), "gas": gas_limit, "tip_wei": int(tip),
         "max_fee_wei": int(fees.get("maxFeePerGas", fees.get("gasPrice", 0))),
         "plan": plan, "st": st, "prep": _pt.summary(), "tx": tx,
         "status": "signed", "key": shot.get("key") or (shot["asset"], shot["round"]),
         "wake": asyncio.Event()}             # BR20a/b: fire_at ждёт его до t_send
    if shot.get("kind") == "transmit":
        e["go"] = True                        # BR20b: цена уже во флешблоке — отправка сразу
    with _lock:
        shot["live"].append(e)
        _stats["live_signed"] += 1
        # BR20a: разлок пришёл, пока раунд подписывался (confirm ~0.3–1 с) — уходит сразу
        _late = shot.get("unlocked") and _unlock_enabled() and not e.get("go")
        # LSN (07.11): U1F (SVR_SHOT_UNLOCK_FIRE=0) откатывал только выстрелы, подписанные ДО разлока; дописанный
        # после — уходил здесь мимо флага (2325: 0xACc63ce6 late_sign +369 мс → MorphoSkipped −$0.32, nonce 274 висел 26 с)
        _late_nofire = bool(_late and not getattr(config, "SVR_SHOT_UNLOCK_FIRE", True))
        _late_go = bool(_late and not _late_nofire and not _atlas_took(borrower))
        if _late_nofire:
            e["nofire"] = True
            _stats["unlock_nofire"] = _stats.get("unlock_nofire", 0) + 1
        if _late_go:
            e["go"] = True
            e["t_unlock"] = shot.get("unlocked_at") or time.time()
            e["unlock_src"] = str(shot.get("unlock_src") or "?") + "+late_sign"
    print(f"[SVR_SHOT] live signed N*={shot['n_star']} borrower={borrower} "
          f"{record.get('collateral_symbol')}/{record.get('debt_symbol')} "
          f"hf_onchain={state['hf']:.4f} → hf_round={st['hf']:.4f} est=${est:,.2f} "
          f"gas={gas_limit} tip={tip / 1e9:.4f}gwei"
          f"{f'(cap {capped_from / 1e9:.4f})' if capped_from else ''} op={operator.address[:10]} nonce={nonce} "
          f"send_in={t_send - time.time():.2f}s legs={len(plan.get('legs') or [])} prep={_pt.line()}")
    from workers import sniper_broadcast as _sb
    if e.get("go"):
        _direct(e, "transmit" if shot.get("kind") == "transmit" else "late_sign")
    asyncio.run_coroutine_threadsafe(fire_at(e), _sb._hot_loop)
    if e.get("go"):
        _wake(e)
    if _late_nofire:                      # LSN: тот же откат, что у выстрелов раунда на разлоке (on_unlock nofire)
        print(f"[SVR_SHOT] unlock nofire late_sign {borrower[:10]} nonce={nonce}: подписан после разлока "
              f"(SVR_SHOT_UNLOCK_FIRE=0) — откат")
        if _release(e, "atlas_took"):
            with _lock:
                _stats["live_aborted"] += 1
    try:
        # BR5: подписанный выстрел — и ушедший, и отменённый (разлок Atlas) — со своим логом:
        # окно ±30 с от момента отправки охватывает и подпись, и судьбу выстрела.
        import services.fire_log as _fl
        _fl.mark_fire(f"svr_{shot['n_star']}_{borrower[:10]}", borrower,
                      f"svr_shot nonce={nonce}", t_send)
    except Exception:
        pass
    return e


# ── BR9d: совместная продажа выстрелов одного N* ─────────────────────────────

def _tick_getter():
    from services import v5_pool_state as _pools
    return _pools.get_ticks if _pools.tick_mode() == "on" else None


def _arm_joint(shot: dict, adapter, lanes: list, ratio, t_send: float, *,
               steps: dict | None = None, before_sign=None) -> list:
    """SVR_SHOT_JOINT: до SVR_SHOT_JOINT_MAX целей раунда.
      1. confirm целей ПАРАЛЛЕЛЬНО (ширина MORPHO_PARALLEL_CANDIDATES — BR2a-2: узлы confirm держат ×8);
      2. план — ПОСЛЕДОВАТЕЛЬНО по убыванию приза, каждый на пулах ПОСЛЕ предыдущих выстрелов
         (morpho_v5_router.consume_legs): все выстрелы раунда продают один залог в одни пулы;
      3. полоса — с наибольшим свободным остатком (баланс − резерв gasLimit × maxFee её выстрелов
         раунда); чаевые не выше предыдущего выстрела плана: порядок в блоке Base — по priority fee,
         он и должен совпасть с порядком, в котором выстрелы сдвигали пулы в модели."""
    top = int(getattr(config, "SVR_SHOT_JOINT_MAX", 12))
    cands = _round_cands(shot)[:top]
    if not cands:
        return []
    width = max(1, min(int(getattr(config, "MORPHO_PARALLEL_CANDIDATES", 8)), len(cands)))
    t0 = time.time()

    def conf(c):
        try:
            return _confirm_one(shot, c[0], ratio)
        except Exception as ex:
            _skip("prep_error", f"{c[0][:10]} {type(ex).__name__}: {str(ex)[:100]}")
            return None
    with ThreadPoolExecutor(max_workers=width, thread_name_prefix="svr_joint") as ex:
        confirmed = list(ex.map(conf, cands))
    confirm_ms = (time.time() - t0) * 1000
    t1 = time.time()
    if before_sign is not None:
        before_sign()
    t2 = time.time()
    out = _sign_seq(shot, adapter, lanes, [(c[0], r) for c, r in zip(cands, confirmed)], t_send)
    if steps is not None:
        steps["confirm"] = confirm_ms
        steps["pools_wait"] = (t2 - t1) * 1000.0
        steps["sign"] = (time.time() - t2) * 1000.0
    _joint_report(shot, adapter, out, top, mode="on", confirm_ms=confirm_ms)
    return out


def _sign_seq(shot: dict, adapter, lanes: list, items: list, t_send: float) -> list:
    """BR9d: план — по убыванию приза на пулах ПОСЛЕ предыдущих выстрелов, полоса — с наибольшим
    свободным остатком, чаевые не выше предыдущего. items: [(borrower, (record, state, st) | None)]."""
    from cache import operator_pool as _op_pool
    from core.adapters import morpho_v5_router as _router
    from services import v5_pool_state as _pools

    overlay: dict = {}
    get_ticks = _tick_getter()
    prev_tip = None
    out = []
    for borrower, c in items:
        if c is None:
            continue
        record, state, st = c
        _t_item = time.perf_counter()
        try:
            plan = adapter.plan_liquidation(record, st, pool_overlay=overlay)
        except Exception as ex:
            _skip("prep_error", f"{borrower[:10]} {type(ex).__name__}: {str(ex)[:100]}")
            continue

        # LC (29.10): остаток полосы — по общему учёту обязательств (выстрелы этого раунда _sign_one
        # кладёт туда же), а не только по подписям этого раунда
        op = max(lanes, key=lambda a: _op_pool.free_balance_wei(a.address))
        try:
            e = _sign_one(shot, borrower, record, state, st, adapter, op, t_send, plan=plan,
                          balance_wei=_op_pool.free_balance_wei(op.address),
                          tip_cap_wei=max(1, prev_tip - 1) if prev_tip else None)
        except Exception as ex:
            _skip("prep_error", f"{borrower[:10]} {type(ex).__name__}: {str(ex)[:100]}")
            e = None
        if not e:
            continue
        out.append(e)
        prev_tip = e["tip_wei"]
        try:
            _router.consume_legs(plan.get("legs") or [], _pools.get_state, time.time(), get_ticks, overlay)
        except Exception as ex:          # наложение не построено — дальше планы как независимые
            _skip("joint_overlay", f"{type(ex).__name__}: {str(ex)[:80]}")
        e["item_ms"] = (time.perf_counter() - _t_item) * 1000.0     # PT: цель целиком (план+подпись+наложение)
    return out


def _joint_report(shot: dict, adapter, out: list, top: int, *, mode: str,
                  confirm_ms: float | None = None) -> None:
    """[SVR_SHOT] joint — в ОБОИХ состояниях SVR_SHOT_JOINT (правило 2): подписанные выстрелы раунда
    одной и другой моделью. off: est_indep — то, что подписано (независимые планы), est_joint — те же
    цели, перепланированные на пулах после предыдущих (тень, без RPC), joint_short — сколько из них
    совместно не окупились бы (будущий ProfitTooLow при независимом плане); on: наоборот.
    cut — цели раунда за потолком (SVR_SHOT_LIVE_MAX / SVR_SHOT_JOINT_MAX)."""
    n_c = len(shot.get("cands") or [])
    if not out and n_c <= top:
        return
    from core.adapters import morpho_v5_router as _router
    from services import v5_pool_state as _pools
    get_ticks = _tick_getter()
    signed = sum(e["est"] for e in out)
    other = 0.0
    short = 0
    pools: dict = {}
    overlay: dict = {}
    for e in out:
        legs = (e.get("plan") or {}).get("legs") or []
        for leg in legs:
            for h in leg.get("hops") or []:
                pools[str(h[0]).lower()] = pools.get(str(h[0]).lower(), 0) + 1
        try:
            p2 = adapter.plan_liquidation(e["record"], e["st"],
                                          pool_overlay=overlay if mode == "off" else None)
            est2 = adapter.estimate_net_profit_usd(e["record"], p2)
            if mode == "off":
                _router.consume_legs(p2.get("legs") or [], _pools.get_state, time.time(), get_ticks, overlay)
        except Exception:
            est2 = 0.0
        other += est2
        if mode == "off" and est2 < _min_profit():
            short += 1
    shared = sum(1 for v in pools.values() if v > 1)
    with _lock:
        _stats["joint_rounds"] = _stats.get("joint_rounds", 0) + 1
        _stats["joint_short"] = _stats.get("joint_short", 0) + short
    est_indep, est_joint = (signed, other) if mode == "off" else (other, signed)
    print(f"[SVR_SHOT] joint mode={mode} N*={shot['n_star']} {shot['asset']} round={shot['round']} "
          f"cands={n_c} top={top} cut={max(0, n_c - top)} signed={len(out)} shared_pools={shared} "
          f"est_indep=${est_indep:,.2f} est_joint=${est_joint:,.2f} joint_short={short}"
          f"{f' confirm={confirm_ms:.0f}ms' if confirm_ms is not None else ''}")


def _release(e: dict, why: str) -> bool:
    """Отменить подписанный выстрел. True — nonce откатан; False — после нас кошелёк уже
    выдал следующий nonce, и откат оставил бы его транзакцию за дырой."""
    from cache import operator_pool as _op_pool
    from cache.execution_state import clear_execution
    # BR15a: проверка «верхний ли» и откат — одним вызовом под замком полосы (раньше между
    # ними снайпер успевал взять следующий nonce → дыра, 08.10 04:21 op 0x3F41272b).
    if _op_pool.is_registered(e["operator"]) and \
            not _op_pool.release_if_top_for(e["operator"], e["nonce"]):
        return False
    clear_execution(e["borrower"])
    e["status"] = why
    return True


async def fire_at(e: dict) -> None:
    """В горячем loop'е: ждать момента отправки и отправить подписанную tx."""
    import core.kill_switch as _ks
    from core.execution_paths import EXEC_PATH_PROTOCOL_MORPHO
    from workers.sniper_broadcast import _fire_async_coro
    delay = e["t_send"] - time.time()
    if delay > 0:
        ev = e.get("wake")
        if ev is None:
            await asyncio.sleep(delay)
        elif not ev.is_set() and not e.get("go"):
            try:                          # BR20a/b: разлок (или transmit) будит раньше t_send
                await asyncio.wait_for(ev.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    now = time.time()
    with _lock:
        if e.get("status") != "signed":
            return                        # BR12: откатан сверху вниз на разлоке, пока ждали
        shot = _shots.get(e["key"])
        go = bool(e.get("go"))
    abort = ""
    if e.get("t_direct"):
        pass                              # SEQ: уже в секвенсере — откатывать nonce нельзя
    elif go:
        pass                              # BR20a/b: отправка по событию — ни разлок, ни t_send не помеха
    elif _atlas_took(e["borrower"]):
        abort = "atlas_took"              # RA: цель уже ликвидирована во флешблоке — по таймеру не шлём
    elif shot is not None and shot["unlocked"]:
        abort = "unlocked"
    elif _unlock_enabled() and not _timer_enabled() and not _nstar_no_unlock(shot):
        abort = "no_unlock"               # BR20a: разлока не было — таймер N* выключен (DN: после Denim — в N*)
    elif now - e["t_send"] > float(getattr(config, "SVR_SHOT_LATE_SEC", 0.4)):
        abort = "late"
    if not abort and not e.get("t_direct") and (now < _ks.EXEC_PAUSED_UNTIL or _ks.KILL_EVENT.is_set()):
        abort = "kill_switch"
    b, rec = e["borrower"], e["record"]
    kind = (shot or {}).get("kind", "round")
    if go:
        _lbl = "transmit" if kind == "transmit" else "unlock"
        _t0 = e.get("t_unlock") or e["t_signed"]
        _when = f"+{(now - _t0) * 1000:.0f}ms после {'подписи' if kind == 'transmit' else 'разлока'}"
    else:
        _lbl, _when = "timer", f"at t_send{(now - e['t_send']) * 1000:+.0f}ms"
        if not abort and _unlock_enabled() and not _timer_enabled() and _nstar_no_unlock(shot):
            _lbl = "nstar"                # DN: раунд без разлока — в N*
            with _lock:
                _stats["nstar_no_unlock"] = _stats.get("nstar_no_unlock", 0) + 1
            print(f"[SVR_SHOT] nstar no_unlock {e['borrower'][:10]} N*={(shot or {}).get('n_star')} "
                  f"nonce={e['nonce']} tip={e['tip_wei'] / 1e9:.3f}gwei est=${e['est']:.2f} {_when}")
    if config.SNIPER_DRY_RUN:
        if not _release(e, "dry_run"):
            from cache.execution_state import clear_execution
            clear_execution(b)
        with _lock:
            _stats["live_dry"] += 1
        print(f"[DRY_RUN] SVR_SHOT FIRE {_lbl + ' ' if go else ''}{b[:10]} {rec.get('collateral_symbol')}/"
              f"{rec.get('debt_symbol')} est=${e['est']:.2f} tip={e['tip_wei'] / 1e9:.4f}gwei "
              f"gas={e['gas']} {_when}"
              f"{' (would abort: ' + abort + ')' if abort else ''}")
        return
    if abort:
        with _lock:
            if e.get("status") != "signed":
                return                    # BR12: уже откатан сверху вниз на разлоке
        if abort == "no_unlock":
            _release_round_topdown(e["key"], abort)   # выстрелы раунда на той же полосе — сверху
            with _lock:
                if e.get("status") != "signed":
                    return                # откатан вместе с раундом
        if abort == "atlas_took" and getattr(config, "SVR_SHOT_TOOK_TOPDOWN", True):
            _release_took_topdown(abort)  # ATD: все взятые на полосах — сверху вниз
            with _lock:
                if e.get("status") != "signed":
                    return
        if _release(e, abort):
            with _lock:
                _stats["live_aborted"] += 1
            print(f"[SVR_SHOT] live abort {abort} {b[:10]} nonce={e['nonce']} откатан")
            return
        if abort == "unlocked" and getattr(config, "SVR_SHOT_ABORT_TOPDOWN", False):
            _release_topdown("unlocked")  # подпирающий тоже разлочен? — снять его и нас
            with _lock:
                if e.get("status") != "signed":
                    return
        print(f"[SVR_SHOT] live abort {abort} {b[:10]}: nonce {e['nonce']} уже подпёрт "
              f"следующим — отправляем (v5 вернёт MorphoSkipped, если поздно)")
    with _lock:
        if e.get("status") != "signed":
            return                        # BR12: откатан на разлоке из другого потока
        e["status"] = "sent"              # захват под _lock: откат сверху вниз его не тронет
    e["t_fired"] = now
    with _lock:
        _stats["live_sent"] += 1
    await _fire_async_coro(
        e["raw_tx"], b, e["est"], e["hf_round"], now, e["t_signed"],
        rec.get("collateral_symbol", ""), rec.get("debt_symbol", ""),
        EXEC_PATH_PROTOCOL_MORPHO, 0.0, 0.0, e["nonce"],
        debt_to_cover_usd=float(rec.get("debt_usd", 0.0) or 0.0),
        liq_bonus=float(rec.get("liq_bonus", 0.05) or 0.05),
        trigger_reason="svr_shot" if _lbl == "timer" else f"svr_{_lbl}",
        operator_address=e["operator"].address,
        stages={"t_wake": e.get("t_unlock") or e["t_signed"], "t_sign": e["t_signed"],
                "tip_gwei": e["tip_wei"] / 1e9,
                "tip_mode": f"svr_{_lbl} {_when}"},
    )
    if go:
        with _lock:
            _stats[f"{_lbl}_sent"] = _stats.get(f"{_lbl}_sent", 0) + 1
        print(f"[SVR_SHOT] {_lbl} FIRE {b[:10]} {rec.get('collateral_symbol')}/{rec.get('debt_symbol')} "
              f"tx={e['tx_hash'][:14]} est=${e['est']:.2f} tip={e['tip_wei'] / 1e9:.4f}gwei {_when}"
              f"{' via=' + str(e.get('unlock_src')) if e.get('unlock_src') else ''}")
    else:
        print(f"[SVR_SHOT] live FIRE {b[:10]} tx={e['tx_hash'][:14]} "
              f"at t_send{(now - e['t_send']) * 1000:+.0f}ms (ts(N*){now - e['t_send'] + send_offset(e.get('n_star') or 0):+.3f}s)")


def _landing(shot: dict) -> str:
    """Где сели наши боевые выстрелы раунда: блок относительно N* и idx."""
    parts = []
    for e in shot.get("live") or []:
        if e.get("status") != "sent":
            continue
        try:
            rc = _rpc("eth_getTransactionReceipt", [e["tx_hash"]])
        except Exception:
            rc = None
        if not rc:
            with _lock:
                _stats["landed_missing"] += 1
            parts.append(f"{e['borrower'][:10]}:not_found")
            continue
        d = int(rc["blockNumber"], 16) - shot["n_star"]
        idx = int(rc["transactionIndex"], 16)
        with _lock:
            _stats["landed_nstar" if d == 0 else "landed_early" if d < 0 else "landed_late"] += 1
        e["landed"] = (d, idx, int(rc.get("status", "0x0"), 16))
        parts.append(f"{e['borrower'][:10]}@{d:+d}/idx{idx}/st{e['landed'][2]}")
    return " ".join(parts)


# ── BR20b: выстрел по transmit фида без SVR ──────────────────────────────────

def _transmit_assets() -> list:
    """Активы BR20b: из списка — только НЕ Dual (у Dual цена ждёт cutoff/разлок — это BR20a)."""
    return [a for a in sorted(getattr(config, "SVR_TRANSMIT_ASSETS", ()) or ())
            if cutoff_for(a) is None and (getattr(config, "CHAINLINK_FEEDS", {}) or {}).get(a)]


def _warm_candidates(asset: str) -> tuple[list, list]:
    """[(hf_model, borrower, record)] рынков, чей оракул читает фид asset, с HF < порога прогрева;
    оракулы, фиды которых ещё не прочитаны (дочитать фоном)."""
    from cache import morpho_asset_index as _aidx
    from cache import morpho_record_cache as _rec
    from services.morpho_positions_fetcher import compute_live_hf_morpho
    from workers.morpho_gate import _engine_price_fn
    hf_max = float(getattr(config, "SVR_TRANSMIT_WARM_HF", 1.02))
    try:                                   # VT2 (06.11): стоящая tx пути 2 видит до VT2_REACH цены — прогрев шире
        from workers import vt2_transmit as _vt2
        if _vt2.enabled():
            hf_max = max(hf_max, float(getattr(config, "VT2_WARM_HF", 1.03)))
    except Exception:
        pass
    out, unknown = [], []
    for i, b in enumerate(_aidx.borrowers_for(asset)):
        if not i & 63:
            _hot_prep.wait_if_hot(bg=True)  # HY-BG: прогрев (~1150 HF на cbETH) — не в окне подписи transmit
        rec = _rec.get(b)
        if not rec:
            continue
        e = feed_exponent(rec.get("oracle"), [asset], fetch=False)
        if e is None:
            if rec.get("oracle"):
                unknown.append(rec["oracle"])
            continue
        if not e:
            continue
        try:
            hf = compute_live_hf_morpho(rec, _engine_price_fn)
        except Exception:
            hf = None
        if hf is None or hf >= hf_max:
            continue
        out.append((hf, b, rec))
    out.sort(key=lambda c: c[0])
    n = int(getattr(config, "SVR_TRANSMIT_WARM_MAX", 12))
    near = out[:n]
    # WP (BR21, пролив 24.10): 12 ближайших к HF=1 — пыль у самого порога; цели $5–45, которые
    # мы перебили бы по чаевым (блоки 53032810/824/839), стояли при HF 1.004–1.009 за этой
    # чертой. Добор — крупнейшие призы в досягаемости раунда (HF < SVR_TRANSMIT_WARM_PRIZE_HF).
    k = int(getattr(config, "SVR_TRANSMIT_WARM_PRIZE_MAX", 0) or 0)
    if k > 0:
        reach = float(getattr(config, "SVR_TRANSMIT_WARM_PRIZE_HF", 1.012))
        floor = float(getattr(config, "SVR_TRANSMIT_WARM_PRIZE_MIN_USD", 5.0))

        def prize(c):
            r = c[2]
            return float(r.get("debt_usd", 0.0) or 0.0) * float(r.get("liq_bonus", 0.0) or 0.0)
        extra = sorted((c for c in out[n:] if c[0] < reach and prize(c) >= floor), key=lambda c: -prize(c))
        near += extra[:k]
    return near, unknown


def transmit_warm_once() -> int:
    """Один проход прогрева: ончейн-состояние позиций у порога + раунд фида, прочитанный ДО и ПОСЛЕ
    (раунд сменился посреди чтения — состояния нельзя отнести к одной цене, проход отбрасывается).
    Возвращает число прогретых позиций."""
    from workers import morpho_gate as _gate
    total = 0
    pools_done = False
    for asset in _transmit_assets():
        cands, unknown = _warm_candidates(asset)
        if unknown:
            _warm_oracles(unknown)
        keep = {c[1].lower() for c in cands}
        with _lock:
            for b in [b for b, w in _warm.items() if w["asset"] == asset and b not in keep]:
                _warm.pop(b, None)
        if not cands:
            continue
        a0 = applied_answer(asset)
        if not a0 or a0[1] <= 0:
            continue
        if not pools_done:
            try:
                from services import v5_pool_state as _pools
                _pools.refresh_once()             # план на горячем пути — по пулам этого прохода
            except Exception:
                pass
            pools_done = True
        width = max(1, min(int(getattr(config, "MORPHO_PARALLEL_CANDIDATES", 8)), len(cands)))

        def conf(c):
            _hot_prep.wait_if_hot(bg=True)
            try:
                return _gate._confirm_sync(c[1], c[2], use_reserved=False)
            except Exception:
                return (None, None, None, "")
        with ThreadPoolExecutor(max_workers=width, thread_name_prefix="svr_warm") as ex:
            res = list(ex.map(conf, cands))
        a1 = applied_answer(asset)
        if not a1 or a1[0] != a0[0]:
            with _lock:
                _stats["transmit_warm_race"] = _stats.get("transmit_warm_race", 0) + 1
            continue
        price = a0[1] / config.chainlink_scale(asset)
        now = time.time()
        n = 0
        with _lock:
            for (hf_m, b, rec), r in zip(cands, res):
                verdict, state = r[0], (r[2] if len(r) > 2 else None)
                if verdict is False and isinstance(state, dict):
                    _warm[b.lower()] = {"asset": asset, "borrower": b, "record": rec, "state": state,
                                        "round": int(a0[0]), "price": price, "ts": now, "hf_model": hf_m}
                    n += 1
                else:                             # уже ликвидируема (реактивный путь) / не прочитана
                    _warm.pop(b.lower(), None)
            _stats["transmit_warm"] = _stats.get("transmit_warm", 0) + n
        total += n
        _warm_log(asset, n, len(cands), a0[0], price)
    return total


_warm_log_last: dict = {}


def _warm_log(asset: str, n: int, m: int, rnd: int, price: float) -> None:
    """Строка прогрева — при смене набора или раз в 60 с (не на каждый проход)."""
    with _lock:
        hfs = sorted(float(w["state"].get("hf", 0) or 0) for w in _warm.values() if w["asset"] == asset)
    sig = (n, rnd)
    last = _warm_log_last.get(asset)
    if last and last[0] == sig and time.time() - last[1] < 60:
        return
    _warm_log_last[asset] = (sig, time.time())
    print(f"[SVR_SHOT] transmit warm {asset} round={rnd} price={price:.4f} warm={n}/{m} "
          f"hf_onchain={','.join(f'{h:.4f}' for h in hfs[:6]) or '—'}")


def transmit_warm_worker() -> None:
    """Поток прогрева BR20b (main.start_workers). При выключенном флаге спит."""
    from core.kill_switch import KILL_EVENT
    while not KILL_EVENT.is_set():
        on = transmit_enabled()
        if not on:                         # VT2G (16.11): стоящей tx пути 2 нужен прогрев и без выстрела по transmit
            try:
                from workers import vt2_transmit as _vt2
                on = _vt2.enabled()
            except Exception:
                on = False
        if on:
            try:
                transmit_warm_once()
            except Exception as e:
                print(f"[SVR_SHOT] transmit warm error: {type(e).__name__}: {str(e)[:120]}")
        KILL_EVENT.wait(float(getattr(config, "SVR_TRANSMIT_WARM_SEC", 6.0)) if on else 30.0)


def on_transmit(asset: str, round_id: int, round_price: float, ev_block: int,
                now: float | None = None) -> dict | None:
    """AnswerUpdated фида без SVR во флешблоке: прогретые цели с HF по цене раунда ниже порога —
    план, подпись и отправка сразу (в своём потоке, лента не ждёт). Возвращает shot (для тестов)."""
    global _tx_pool
    try:                                          # VT2: условие стоящей tx на этот раунд израсходовано
        from workers import vt2_transmit as _vt2
        _vt2.on_transmit(asset, round_id)
    except Exception:
        pass
    if not transmit_enabled() or asset not in _transmit_assets() or round_price <= 0:
        return None
    from workers import morpho_gate as _gate
    now = time.time() if now is None else now
    key = ("transmit:" + asset, int(round_id))
    with _lock:
        if key in _shots:
            return None
        ttl = float(getattr(config, "SVR_TRANSMIT_WARM_TTL_SEC", 30.0))
        warm = [w for w in _warm.values() if w["asset"] == asset and now - w["ts"] <= ttl]
    hf_max = float(getattr(config, "SVR_SHOT_HF_MAX", 1.0))
    thr = hf_max if bool(getattr(config, "SVR_SHOT_HF_EXACT", False)) else _gate._HF_EXEC_THRESHOLD
    cands, gap = [], 0
    for w in warm:
        if int(round_id) != w["round"] + 1:
            gap += 1                              # состояние не той цены — не множим
            continue
        st = round_state(w["state"], w["record"], [asset], round_price / w["price"])
        if st is None or st["hf"] >= thr:
            continue
        prize = float(w["record"].get("debt_usd", 0.0) or 0.0) * float(w["record"].get("liq_bonus", 0.0) or 0.0)
        cands.append((w["borrower"], w["record"], w["state"], st, prize))
    cands.sort(key=lambda c: -c[4])
    shot = {"asset": asset, "round": int(round_id), "price": float(round_price), "key": key,
            "kind": "transmit", "ev_block": int(ev_block), "cutoff": 0.0,
            "n_star": int(ev_block), "t_star": now, "planned_at": now, "source": "preconf",
            "sources": {"preconf": now}, "syms": [asset], "borrowers": [c[0] for c in cands],
            "markets": [], "oracles": [], "prize": sum(c[4] for c in cands), "unlocked": False,
            "cands": [(c[0], c[4]) for c in cands], "live": []}
    with _lock:
        _shots[key] = shot
        _stats["transmit_rounds"] = _stats.get("transmit_rounds", 0) + 1
        _stats["transmit_cands"] = _stats.get("transmit_cands", 0) + len(cands)
    line = (f"[SVR_SHOT] transmit {asset} round={round_id} price={round_price:.4f} blk={ev_block} "
            f"warm={len(warm)} round_gap={gap} fire={len(cands)} prize≈${shot['prize']:,.0f}")
    if not cands:
        print(line)
    shadow = []
    if not cands and bool(getattr(config, "SVR_TRANSMIT_SHADOW_PREP", True)):
        # PT: боевых целей нет — тень подготовки на прогретых (замер под живой нагрузкой, без отправки)
        for w in warm:
            if int(round_id) != w["round"] + 1:
                continue
            st = round_state(w["state"], w["record"], [asset], round_price / w["price"])
            if st is not None:
                shadow.append((w["borrower"], w["record"], w["state"], st))
        shadow = shadow[:int(getattr(config, "SVR_TRANSMIT_SHADOW_PREP_MAX", 4))]
    if not cands and not shadow:
        return shot
    if not cands:
        # TPS (15.10): приоритет над реактивным путём и для тени — замер эффекта TP без боевых целей.
        # Ставится в shot ДО запуска тени: обработчик ленты читает shot["tp_ms"] после возврата.
        if bool(getattr(config, "SVR_TRANSMIT_SHADOW_TP", True)):
            shot["tp_ms"] = float(getattr(config, "SVR_TRANSMIT_REACTIVE_DELAY_MS", 40.0))
        # HY (28.10): тень — с тем же окном уступки GIL, что боевой (замер эффекта на каждом transmit)
        if bool(getattr(config, "SVR_TRANSMIT_HOT_SHADOW", True)):
            shot["hy_tok"] = _hot_prep.enter()
        # PT: своя очередь — боевой выстрел следующего раунда никогда не ждёт тень
        _shadow_pool().submit(_shadow_prep_safe, shot, shadow, time.perf_counter())
        return shot
    with _prep_pool_lock:
        if _tx_pool is None:
            _tx_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="svr_transmit")
    shot["hy_tok"] = _hot_prep.enter()            # HY (28.10): переборы hot loop уступают GIL до подписи
    _tx_pool.submit(_arm_transmit_safe, shot, cands)
    # FX: печать после постановки выстрела — print идёт через общий замок TeeLogger (как FBLAT у разлока)
    print(line)
    return shot


_shadow_acct = []
_shadow_pool_ref = []


def _shadow_pool():
    with _prep_pool_lock:
        if not _shadow_pool_ref:
            _shadow_pool_ref.append(ThreadPoolExecutor(max_workers=1, thread_name_prefix="svr_shadow_prep"))
    return _shadow_pool_ref[0]


def _shadow_prep_safe(shot: dict, items: list, t_queued: float) -> None:
    try:
        _shadow_prep(shot, items, t_queued)
    except Exception as e:
        print(f"[SVR_SHOT] transmit shadow-prep error: {type(e).__name__}: {str(e)[:120]}")
    finally:
        _hot_prep.leave(shot.get("hy_tok"))


def _shadow_prep(shot: dict, items: list, t_queued: float) -> list:
    """PT: те же шаги, что _sign_seq + _sign_one (план с наложением, оценка, calldata, ставка, подпись),
    но подпись одноразовым ключом, без nonce/claim/отправки. Строка `transmit shadow-prep`:
    queue — ожидание потока svr_transmit; items — цель/подготовка_wall/cpu; steps — шаги первой цели."""
    from cache.gas_cache import get_fire_fee_params_wei
    from core.adapters import morpho_v5_router as _router
    from core.adapters import registry as _reg
    from services import v5_pool_state as _pools
    from workers import morpho_gate as _gate
    if not _shadow_acct:
        from eth_account import Account
        _shadow_acct.append(Account.create())
    acct = _shadow_acct[0]
    adapter = _reg.get_adapter("morpho")
    t0 = time.perf_counter()
    queue_ms = (t0 - t_queued) * 1000.0
    overlay: dict = {}
    get_ticks = _tick_getter()
    res = []
    for borrower, record, _state, st in items:
        t_item = time.perf_counter()
        pt = _PrepTimer()
        try:
            plan = adapter.plan_liquidation(record, st, pool_overlay=overlay)
            pt.mark("plan")
            est = adapter.estimate_net_profit_usd(record, plan)
            pt.mark("est")
            calldata = adapter.build_liquidation(record, borrower, st, plan)
            pt.mark("build")
            gas_limit, exp_gas = _gate.v5_gas_for_plan(plan)
            fees = get_fire_fee_params_wei(config.GAS_MULTIPLIER_ATTACK, est_profit_usd=max(est, 0.01),
                                           gas_limit=gas_limit, balance_wei=10 ** 18, race=True,
                                           expected_gas=exp_gas)
            tx = {"to": adapter.contract_address, "data": calldata, "gas": gas_limit, "nonce": 0,
                  "chainId": config.CHAIN_ID, **fees}
            if "maxFeePerGas" in fees:
                tx["type"] = 2
            pt.mark("fee")
            acct.sign_transaction(tx)
            pt.mark("sign")
        except Exception as ex:
            res.append({"err": f"{type(ex).__name__}: {str(ex)[:60]}"})
            continue
        try:                             # как _sign_seq: наложение не построено — дальше планы независимые
            _router.consume_legs(plan.get("legs") or [], _pools.get_state, time.time(), get_ticks, overlay)
        except Exception:
            pass
        res.append({"item_ms": (time.perf_counter() - t_item) * 1000.0, "prep": pt.summary(), "pt": pt})
    ok = [r for r in res if "err" not in r]
    errs = [r["err"] for r in res if "err" in r]
    with _lock:
        _stats["transmit_shadow_prep"] = _stats.get("transmit_shadow_prep", 0) + 1
    print(f"[SVR_SHOT] transmit shadow-prep {shot['asset']} round={shot['round']} n={len(ok)}/{len(items)} "
          f"tp={shot.get('tp_ms', 0):.0f}ms {_hot_prep.since(shot.get('hy_tok'))} "
          f"total={(time.perf_counter() - t0) * 1000:.0f}ms queue={queue_ms:.0f}ms items={_items_line(ok)}"
          + (f" steps1={ok[0]['pt'].line()}" if ok else "") + (f" errs={errs[:2]}" if errs else ""))
    return res


def _arm_transmit_safe(shot: dict, cands: list) -> None:
    try:
        arm_transmit(shot, cands)
    except Exception as e:
        _skip("prep_error", f"transmit {shot['asset']}: {type(e).__name__}: {str(e)[:120]}")
    finally:
        _hot_prep.leave(shot.get("hy_tok"))


def arm_transmit(shot: dict, cands: list) -> list:
    """Подпись и отправка выстрелов transmit (fire_at будится сразу — e["go"])."""
    from cache.execution_state import is_executing
    from workers import sniper_broadcast as _sb
    if _sb._hot_loop is None:
        _skip("no_hot_loop", "broadcast loop не поднят")
        return []
    from core.adapters import registry as _reg
    adapter = _reg.get_adapter("morpho")
    lanes = _lanes(adapter)
    if not lanes:
        _skip("no_operator", "нет зарегистрированных кошельков Morpho")
        return []
    t0 = time.time()
    items = [(b, (rec, state, st)) for b, rec, state, st, _p in
             cands[:int(getattr(config, "SVR_SHOT_JOINT_MAX", 12))] if not is_executing(b)]
    # t_send — только дедлайн подготовки (_sign_one: too_late); отправка — по e["go"] сразу
    out = _sign_seq(shot, adapter, lanes, items, t0 + 1.0)
    print(f"[SVR_SHOT] transmit signed {shot['asset']} round={shot['round']} {len(out)}/{len(items)} "
          f"in {(time.time() - t0) * 1000:.0f}ms items={_items_line(out)} {_hot_prep.since(shot.get('hy_tok'))}")
    if out:
        t = threading.Timer(6.0, _transmit_landed_safe, args=(shot,))
        t.daemon = True
        t.start()
    return out


def _transmit_landed_safe(shot: dict) -> None:
    try:
        landed = _landing(shot)
        print(f"[SVR_SHOT] transmit landed {shot['asset']} round={shot['round']} "
              f"blk={shot['n_star']} ours: {landed or '—'}")
    except Exception as e:
        print(f"[SVR_SHOT] transmit landed error: {type(e).__name__}: {str(e)[:100]}")


# ── сверка после N* ──────────────────────────────────────────────────────────

def _urls() -> list[str]:
    try:
        from workers.svr_apply_scheduler import _svr_http_urls
        return _svr_http_urls()
    except Exception:
        return []


def _rpc(method: str, params: list):
    last = None
    for url in _urls():
        try:
            r = _http().post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}, timeout=4)
            j = r.json()
            if "error" in j:
                last = j["error"]
                continue
            return j.get("result")
        except Exception as e:
            last = e
    raise RuntimeError(f"all SVR urls failed: {str(last)[:80]}")


# V5E (20.11): постоянный пул на узел вместо нового потока на каждый запрос гонки. _http() — Session на поток:
# новый поток = новое TCP+TLS к узлу; проба 20.11: _rpc_race 17% CPU бота, из них 95% — рукопожатие TLS
# (applied_answer прогрева transmit раз в 6 с × 2 × 5 узлов). 2 потока на узел: зависший узел не задерживает
# остальные, а свежий запрос не ждёт за старым дольше одного таймаута.
_race_pools: dict = {}
_race_pools_lock = threading.Lock()


def _race_pool(url: str) -> ThreadPoolExecutor:
    p = _race_pools.get(url)
    if p is None:
        with _race_pools_lock:
            p = _race_pools.get(url)
            if p is None:
                p = _race_pools[url] = ThreadPoolExecutor(max_workers=2, thread_name_prefix="svr_race")
    return p


def _rpc_race(method: str, params: list):
    """PR2132-A: запрос на все SVR-узлы параллельно, первый ответ без ошибки. 17.10 21:32 узлы
    отвечали 429/403/таймаутом по 3–4 с, а последовательный _rpc ждал их по очереди."""
    urls = _urls()
    if not urls:
        raise RuntimeError("no SVR urls")
    timeout = float(getattr(config, "SVR_SHOT_FEED_TIMEOUT_SEC", 1.5))
    done = threading.Event()
    box: list = []
    errs: list = []
    blk = threading.Lock()

    def one(url):
        if done.is_set():                                # V5E: гонка уже решена, пока ждали в очереди узла
            return
        try:
            r = _http().post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}, timeout=timeout)
            j = r.json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:80])
            with blk:
                if not box:
                    box.append(j.get("result"))
                    done.set()
        except Exception as e:
            with blk:
                errs.append(e)
                if len(errs) == len(urls):
                    done.set()
    for u in urls:
        _race_pool(u).submit(one, u)
    done.wait(timeout + 0.5)
    if box:
        return box[0]
    raise RuntimeError(f"all SVR urls failed: {str(errs[-1] if errs else 'timeout')[:80]}")


def _price_at(oracle: str, block: int) -> int:
    res = _rpc("eth_call", [{"to": oracle, "data": _PRICE_SELECTOR}, hex(block)])
    return int(res or "0x0", 16)


def _verify_safe(key) -> None:
    try:
        verify(key)
    except Exception as e:
        _stats["verify_err"] += 1
        print(f"[SVR_SHOT] verify error {key}: {type(e).__name__}: {str(e)[:100]}")


def _verify_oracle(shot: dict) -> str | None:
    """Первый оракул, который фид раунда читает; неизвестные (сбой RPC) — запасной
    вариант; оракулы, которые фид точно не читают (ratio LST/WETH), исключены."""
    unknown = None
    for o in shot["oracles"]:
        e = feed_exponent(o, shot["syms"])
        if e:
            return o
        if e is None and unknown is None:
            unknown = o
    return unknown


def verify(key) -> dict | None:
    """oracle.price() в N*−1 / N* и Morpho Liquidate в N*…N*+1 (после Denim N*…N*+10) по рынкам фида."""
    with _lock:
        shot = _shots.get(key)
    if not shot:
        return None
    n = shot["n_star"]
    oracle = _verify_oracle(shot)
    if oracle is None:
        print(f"[SVR_SHOT] verify {shot['asset']} round={shot['round']} N*={n} skip: "
              f"ни один оракул рынков фида его не читает")
        return None
    p_prev, p_star = _price_at(oracle, n - 1), _price_at(oracle, n)
    p_before = _price_at(oracle, n - 2)
    changed_at_star = p_star != p_prev
    early = p_prev != p_before           # сменился раньше N* — разлок/иной механизм
    from services.flashblocks_feed import _T_MORPHO_LIQ
    winners: list = []
    win_tx: list = []
    if shot["markets"]:
        # VA (24.10): при разлоке Atlas цели берутся в блоке разлока (N*−4 у WETH 9780) — окно с ev_block раунда,
        # иначе verify писал `liquidations=0 winners: —`, хотя Atlas взял цели в своей tx.
        lo = min(n, int(shot.get("ev_block") or n)) if shot.get("unlocked") else n
        logs = _rpc("eth_getLogs", [{
            "fromBlock": hex(lo), "toBlock": hex(n + _bt.scale_blocks(1, n)),   # DN: после Denim N*…N*+10 (те же 2 с;
                                                                             # реакция садится в N+2, не в N+1)
            "address": config.MORPHO_BLUE_ADDRESS,
            "topics": [_T_MORPHO_LIQ, shot["markets"]],
        }]) or []
        for lg in logs:
            borrower = "0x" + lg["topics"][3][-40:]
            winners.append((int(lg["blockNumber"], 16), int(lg["transactionIndex"], 16), borrower))
            win_tx.append(lg.get("transactionHash") or "")
    ours = {b.lower() for b in shot["borrowers"]}
    hit = [w for w in winners if w[2].lower() in ours]
    with _lock:
        _stats["verified"] += 1
        _stats["nstar_match" if (changed_at_star and not early) else "nstar_miss"] += 1
        _stats["winners"] += len(winners)
        _stats["winners_predicted"] += len(hit)
    shot["verify"] = {"changed_at_star": changed_at_star, "early": early,
                      "winners": winners, "predicted": len(hit)}
    w_txt = " ".join(f"{b[:10]}@{blk - n:+d}/idx{idx}" for blk, idx, b in winners[:8])
    landed = _landing(shot)                                          # B4b
    if landed:
        shot["verify"]["landed"] = landed
    print(f"[SVR_SHOT] verify {shot['asset']} round={shot['round']} N*={n} "
          f"price_changed_at_N*={changed_at_star} earlier={early} "
          f"{'unlocked ' if shot['unlocked'] else ''}"
          f"| liquidations={len(winners)} predicted={len(hit)}/{len(shot['borrowers'])} "
          f"{w_txt}")
    if landed:
        print(f"[SVR_SHOT] landed {shot['asset']} round={shot['round']} N*={n} ours: {landed} "
              f"| winners: {w_txt or '—'}")
    shot["verify"]["winner_tx"] = win_tx
    try:
        _our_round(shot)
    except Exception as e:
        print(f"[SVR_SHOT] our_round error: {type(e).__name__}: {str(e)[:100]}")
    return shot["verify"]


def _is_our_round(shot: dict) -> bool:
    """BR13b: у раунда есть цели, и Atlas не разлочил его до момента отправки."""
    if not shot.get("borrowers"):
        return False
    t_send = shot["t_star"] + send_offset(shot["n_star"])
    ua = shot.get("unlocked_at")
    return not (shot.get("unlocked") and (ua is None or ua < t_send))


def _winner_txt(n_star: int, w: tuple, tx_hash: str) -> str:
    """Победитель: блок/idx, отправитель, ставка, Atlas ли (по tx)."""
    blk, idx, borrower = w
    who, tip = "?", "?"
    if tx_hash:
        try:
            tx = _rpc("eth_getTransactionByHash", [tx_hash]) or {}
            who = str(tx.get("from") or "?")[:10]
            _tip = tx.get("maxPriorityFeePerGas") or tx.get("gasPrice")
            if _tip:
                tip = f"{int(_tip, 16) / 1e9:.3g}"
            if str(tx.get("to") or "").lower() == str(getattr(config, "ATLAS_ENTRYPOINT_BASE", "")).lower():
                who += " 🏛ATLAS"
        except Exception:
            pass
    return f"{borrower[:10]} N*{blk - n_star:+d}/idx{idx} от {who} tip={tip}gwei"


def _our_round(shot: dict) -> bool:
    """BR13b: «наш раунд» — главный экзамен выстрела по времени. Строка журнала — в обоих состояниях
    флага SVR_SHOT_TG_ROUND, сообщение владельцу — только при on. Вызывается из verify (таймер)."""
    if not _is_our_round(shot):
        return False
    with _lock:
        _stats["our_rounds"] = _stats.get("our_rounds", 0) + 1
    v = shot.get("verify") or {}
    n = shot["n_star"]
    on = bool(getattr(config, "SVR_SHOT_TG_ROUND", False))
    ours = []
    for e in shot.get("live") or []:
        ld = e.get("landed")
        where = (f"N*{ld[0]:+d}/idx{ld[1]}/{'ok' if ld[2] else 'revert'}" if ld
                 else e.get("status", "?"))
        ours.append(f"{e['borrower'][:10]} est=${e['est']:.2f} tip={e['tip_wei'] / 1e9:.3g}gwei → {where}")
    winners = v.get("winners") or []
    txs = v.get("winner_tx") or []
    # TGM (26.10): пуш — шум, если никто не ликвидировал, мы не подписали, и каждую цель цепь
    # отбила (hf_round ≥ 1: книга занижает HF, 0x771bb542 1.0000 против 1.0104 на цепи), а приз мал.
    mute_usd = float(getattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 0.0))
    targets = {b.lower() for b in shot["borrowers"]}
    # TGM2 (30.10): победитель тоже не повод, если взял нашу же цель с призом < порога
    # (20:04 0x07cbf8f7: 0x7cd1dd01 погасил 2 USDC, заработал $0.08).
    muted = (on and not ours and shot["prize"] < mute_usd
             and (targets <= shot.get("hf_ok", set()) if not winners
                  else {str(w[2]).lower() for w in winners} <= targets))
    dup_key = (n, frozenset(targets))
    dup = False
    if on and not muted:
        with _lock:
            dup = dup_key in _round_pushed
            _round_pushed[dup_key] = shot["asset"]
            while len(_round_pushed) > _SHOTS_MAX:
                _round_pushed.pop(next(iter(_round_pushed)))
    print(f"[SVR_SHOT] our_round {shot['asset']} round={shot['round']} N*={n} "
          f"targets={len(shot['borrowers'])} prize≈${shot['prize']:,.0f} "
          f"unlock={'after t_send' if shot.get('unlocked') else 'none'} ours={len(ours)} "
          f"liquidations={len(winners)} "
          f"tg={'muted' if muted else 'dup' if dup else 'on' if on else 'off'}")
    if not on or muted or dup:
        return True
    from tg import notifier as _tg
    w_lines = [_winner_txt(n, w, txs[i] if i < len(txs) else "") for i, w in enumerate(winners[:5])]
    cands = ", ".join(f"{b[:10]} ${p:,.0f}" for b, p in (shot.get("cands") or [])[:5])
    text = (f"🎯 <b>Наш раунд</b> {shot['asset']} round={shot['round']} N*={n}\n"
            f"Atlas не разлочил до отправки{' (разлок позже)' if shot.get('unlocked') else ''}\n"
            f"Цели: {len(shot['borrowers'])}, приз≈${shot['prize']:,.0f} ({cands})\n"
            f"Наши: {'; '.join(ours) if ours else 'не подписаны — см. [SVR_SHOT] live skip'}\n"
            f"Ликвидации N*…N*+1: {len(winners)}"
            + "".join(f"\n• {x}" for x in w_lines)
            + f"\nЦена в N*: {'сменилась' if v.get('changed_at_star') else 'НЕ сменилась'}"
            f"{' (раньше N*)' if v.get('early') else ''}")
    _tg.send_direct(text)
    return True


def get_stats() -> dict:
    with _lock:
        out = dict(_stats)
        if _live_skips:
            out["live_skips"] = dict(_live_skips)
        return out
