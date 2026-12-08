class Opportunity:

    __slots__ = (
        "borrower",           # str: checksummed address
        "score",              # int: 0-100
        "expected_profit",    # float: USD
        "collateral_asset",   # str: checksummed token address
        "collateral_symbol",  # str: e.g. "WETH"
        "debt_asset",         # str: checksummed token address
        "debt_symbol",        # str: e.g. "USDC"
        "debt_to_cover_usd",  # float: USD amount to cover (after close factor)
        "debt_to_cover_wei",  # int: debt token wei amount for flash loan
        "liq_bonus",          # float: e.g. 0.05
        "swap_path",          # bytes: Uniswap V3 encoded path (collateral → debt)
        "min_profit_wei",     # int: 50% of expected profit in debt token wei
        "opp_id",             # int | None: DB opportunities.id (set by decision_worker)
        "attack_mode",        # bool: HF < HF_ATTACK_THRESHOLD → gas × 3, skip DB write
        "calldata",           # bytes: pre-encoded liquidate() calldata (built in decision_worker)
        "atoken_calldata",    # bytes | None: V18-1 aToken fallback calldata (receiveAToken=true path)
        "detected_at",        # float: unix timestamp when hf_worker detected this candidate
        "created_at",         # float: unix timestamp when decision_worker created this opportunity
        "skip_precheck",      # bool: P1 — True when triggered by Chainlink WS (AnswerUpdated), skip getUserAccountData()
    )

    def __init__(
        self,
        borrower: str,
        score: int,
        expected_profit: float,
        collateral_asset: str,
        collateral_symbol: str,
        debt_asset: str,
        debt_symbol: str,
        debt_to_cover_usd: float,
        debt_to_cover_wei: int,
        liq_bonus: float,
        swap_path: bytes,
        min_profit_wei: int,
        calldata: bytes,
        atoken_calldata: bytes | None = None,
        opp_id: int | None = None,
        attack_mode: bool = False,
        detected_at: float = 0.0,
        created_at: float = 0.0,
        skip_precheck: bool = False,
    ):
        import time
        self.borrower          = borrower
        self.score             = score
        self.expected_profit   = round(expected_profit, 2)
        self.collateral_asset  = collateral_asset
        self.collateral_symbol = collateral_symbol
        self.debt_asset        = debt_asset
        self.debt_symbol       = debt_symbol
        self.debt_to_cover_usd = debt_to_cover_usd
        self.debt_to_cover_wei = debt_to_cover_wei
        self.liq_bonus         = liq_bonus
        self.swap_path         = swap_path
        self.min_profit_wei    = min_profit_wei
        self.calldata          = calldata
        self.atoken_calldata   = atoken_calldata
        self.opp_id            = opp_id
        self.attack_mode       = attack_mode
        self.detected_at       = detected_at if detected_at else time.time()
        self.created_at        = created_at if created_at else time.time()
        self.skip_precheck     = skip_precheck
