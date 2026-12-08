class Position:

    __slots__ = (
        "collateral_amount",  # float: collateral in token units (e.g., 1.5 WETH)
        "debt_amount",        # float: total debt in USD
        "liq_price",          # float: collateral USD price at which HF = 1.0
        "collateral_asset",   # str: checksummed token address
        "collateral_symbol",  # str: e.g. "WETH" — symbol of collateral token
        "debt_asset",         # str: checksummed token address
        "debt_symbol",        # str: e.g. "USDC"
        "debt_token_amount",  # float: debt token amount in native units for the selected debt leg
        "debt_price_at_breakdown",  # float: debt USD price at breakdown time
        "volatile_debts",     # tuple[dict, ...]: volatile debt legs for debt-side modelling
        "liq_bonus",          # float: e.g. 0.05
        "debt_liq_price",     # float: debt USD price at which HF = 1.0 (0.0 for stablecoin debt)
        # ── Pre-computed fields (populated by position_breakdown_worker for HF < ATTACK_WINDOW) ──
        "pre_profit",         # float: expected profit USD (0.0 = not computed)
        "pre_calldata",       # bytes | None: encoded liquidate() calldata
        "pre_swap_path",      # bytes | None: Uniswap V3 swap path
        "pre_dtc_wei",        # int: debt_to_cover in wei (0 = not computed)
        "pre_mp_wei",         # int: min_profit in wei (0 = not computed)
        "pre_gas_mul",        # float: gas multiplier used for pre-computation
        "pre_computed_at",    # float: epoch timestamp of last pre-computation (0.0 = never)
        "pre_trigger_price",  # float: liq_price × (1 + PREDICTIVE_TRIGGER_BUFFER) — sniper fires at this price
        "pre_debt_trigger_price",  # float: debt_liq_price × (1 - buffer) — predictive debt-side trigger
        "pre_debt_price",     # float: debt token price at pre-compute time — for drift detection
        # FIX-1: timestamp when liq_price was last computed from on-chain data.
        # Stale liq_price (>60s) can give false HF readings — sniper blocks fire until fresh.
        "liq_price_updated_at",  # float: epoch timestamp liq_price last considered fresh (RPC breakdown OR stable-debt touch)
        # Epoch of last liq_price computed from on-chain data (RPC breakdown / attack_refresh / bootstrap).
        # NOT updated by the stable-debt touch — gives the touch a true breakdown-age reference so it
        # cannot keep liq_price_updated_at fresh for hours after the underlying breakdown went stale.
        "liq_price_breakdown_at",  # float: epoch timestamp of last ON-CHAIN liq_price (0.0 = never)
        # Improvement 3: ratio-based liq threshold for correlated pairs (weETH/WETH etc).
        # corr_ratio_liq = liq_price_usd / WETH_price_at_breakdown
        # HF_ratio = current_ratio / corr_ratio_liq — invariant to ETH price moves.
        # 0.0 for non-correlated pairs.
        "corr_ratio_liq",        # float: collateral/WETH ratio at which HF=1.0
        # True when profit_simulator returned partial_liquidation=True for this position.
        # Used by breakdown_worker to signal sniper for rapid re-attack after partial TX.
        "partial_liq_marker",    # bool: position uses reduced debt_to_cover (pool too shallow)
        # Balancer flash-loan tracking (2026-06-03: fire-time depth re-check).
        "pre_use_balancer",      # bool: calldata uses Balancer 0% FL (OP=15 liquidateManyBalancer)
        "pre_dtc_usd",           # float: debt_to_cover in USD at precompute time (for fire-time depth check)
        # ── FIX-2.1 slow-sweeper (2026-06-10, аудит пролива): подтверждённый on-chain HF ──
        # Источники: attack_window_refresh_worker (Multicall3 getUserAccountData, ≤10s/asset),
        # position_breakdown_worker (_try_direct_hf_update + основной breakdown).
        # Sweeper-условие (sniper_gates._sweeper_confirmed): onchain_hf < 1.0, возраст
        # замера ≤ SWEEPER_HF_MAX_AGE_SEC и HF<1 держится ≥ SWEEPER_MIN_SUB1_AGE_SEC
        # (≥2 блока Arbitrum) → fire в обход oracle-гейтов (ws_lead/unconfirmed/ratio).
        "onchain_hf",            # float: последний HF из getUserAccountData (0.0 = не замерялся)
        "onchain_hf_at",         # float: epoch замера onchain_hf
        "onchain_hf_sub1_since", # float: epoch первого подряд идущего замера с HF<1.0 (0.0 = HF>=1)
        # ── Multi-protocol abstraction (Phase A, 2026-06-17) ──
        # Which lending protocol owns this position. Selects the ProtocolAdapter
        # (core/adapters/) for fetch/HF/gate/calldata. "aave" for all existing
        # positions; Compound/Morpho/Fluid set their own on discovery.
        "protocol",              # str: "aave" | "compound" | "morpho" | "fluid"
    )

    def __init__(
        self,
        collateral_amount: float,
        debt_amount: float,
        liq_price: float,
        collateral_asset: str = "",
        collateral_symbol: str = "",
        debt_asset: str = "",
        debt_symbol: str = "",
        liq_bonus: float = 0.05,
        debt_liq_price: float = 0.0,
        protocol: str = "aave",
    ):
        self.collateral_amount = collateral_amount
        self.debt_amount       = debt_amount
        self.liq_price         = liq_price
        self.collateral_asset   = collateral_asset
        self.collateral_symbol  = collateral_symbol
        self.debt_asset         = debt_asset
        self.debt_symbol       = debt_symbol
        self.debt_token_amount = 0.0
        self.debt_price_at_breakdown = 0.0
        self.volatile_debts    = ()
        self.liq_bonus         = liq_bonus
        self.debt_liq_price    = debt_liq_price
        # Pre-computed defaults
        self.pre_profit        = 0.0
        self.pre_calldata      = None
        self.pre_swap_path     = None
        self.pre_dtc_wei       = 0
        self.pre_mp_wei        = 0
        self.pre_gas_mul           = 0.0
        self.pre_computed_at       = 0.0
        self.pre_trigger_price     = 0.0
        self.pre_debt_trigger_price = 0.0
        self.pre_debt_price        = 0.0
        self.liq_price_updated_at  = 0.0  # FIX-1: set by position_breakdown_worker
        self.liq_price_breakdown_at = 0.0  # set only by on-chain liq_price paths (not stable-debt touch)
        self.corr_ratio_liq        = 0.0  # Improvement 3: ratio threshold for correlated pairs
        self.partial_liq_marker    = False
        self.pre_use_balancer      = False
        self.pre_dtc_usd           = 0.0
        self.onchain_hf            = 0.0   # FIX-2.1: slow-sweeper
        self.onchain_hf_at         = 0.0
        self.onchain_hf_sub1_since = 0.0
        self.protocol              = protocol  # Phase A: multi-protocol selector


def apply_update(pos: "Position", _stream: str = "pos_update", **fields) -> None:
    """Этап 1.1 (HOT_PATH_PROCESS_SPLIT, 2026-06-12): единый сеттер мутаций Position.

    Все in-place мутации ЖИВЫХ Position-объектов (уже опубликованных в watchlist)
    из cold-слоя и hot path идут через эту функцию вместо прямых присваиваний полей.
    Семантика идентична прямым присваиваниям: записываются ровно переданные поля
    (несуществующий слот → AttributeError, fail fast). Это перехватываемая точка
    для будущей репликации hot-процессу: fields — готовый payload снапшота.

    _stream — имя потока для boundary_stats (размерность IPC-транспорта, Этап 0.1).

    Свежесозданные Position ДО публикации (builders в breakdown) заполняются
    прямыми присваиваниями — их граничное событие = watchlist_cache.add_position.
    """
    for k, v in fields.items():
        setattr(pos, k, v)
    _bump(_stream)


def record_onchain_hf(pos: "Position", hf: float, ts: float | None = None) -> None:
    """FIX-2.1: записать подтверждённый on-chain HF (getUserAccountData) в Position.

    Единая точка записи для attack_window_refresh_worker / position_breakdown_worker /
    receipt_collector (re-verify после not_liquidatable реверта). Ведёт
    onchain_hf_sub1_since — с какого момента HF непрерывно < 1.0 (сбрасывается,
    как только замер показывает HF >= 1.0)."""
    if hf <= 0:
        return
    now = ts if ts is not None else _time.time()
    pos.onchain_hf = hf
    pos.onchain_hf_at = now
    if hf < 1.0:
        if pos.onchain_hf_sub1_since <= 0.0:
            pos.onchain_hf_sub1_since = now
    else:
        pos.onchain_hf_sub1_since = 0.0
    _bump("pos_onchain_hf")


import time as _time
from cache.boundary_stats import bump as _bump


def safe_age(ts: float, *, now: float | None = None, never: float = float('inf')) -> float:
    """Compute non-negative age from epoch timestamp, robust to clock skew.

    Returns:
      - ``never`` (default ``inf``) if ``ts`` is falsy / <= 0 (timestamp never set)
      - ``max(0.0, now - ts)`` otherwise (clamps negative age to 0)

    Use this instead of raw ``now - pos.liq_price_updated_at`` to defend against
    NTP step backwards / VM clock drift creating future timestamps that would
    yield negative ages and silently bypass gate-9 STALE_BLOCK checks.
    """
    if not ts or ts <= 0:
        return never
    n = now if now is not None else _time.time()
    diff = n - ts
    return diff if diff > 0.0 else 0.0
