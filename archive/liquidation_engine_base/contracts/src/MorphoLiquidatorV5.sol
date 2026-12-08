// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MorphoLiquidatorV5 (Base; Flare since F10 — Enosys V3 / Algebra callbacks)
 * @notice Morpho Blue liquidator without a flash loan. B5 of the 2026-09-27 full review
 *         (liquidation_engine_base_v2/docs/2026-09-27_LE_BASE_FULL_REVIEW.md §4.3, §4.5).
 *
 * Flow (one tx, one external entry point):
 *   precheck (views only) ── not liquidatable / already taken / expired → emit Skipped, return
 *   └─ MORPHO.liquidate(…, data)
 *        Morpho sends the seized collateral FIRST, then calls onMorphoLiquidate(repaid, data),
 *        and only after that pulls `repaidAssets` of the loan token from us.
 *        └─ onMorphoLiquidate: sell the collateral along `legs`, check the loan-token delta
 *           ≥ repaidAssets + minProfit, approve Morpho for repaidAssets.
 *   └─ sweep the profit (loan token) and any unsold collateral to the owner.
 *
 * Why this shape (vs FlashLiquidatorProtocol v4):
 *   - No Aave flashLoanSimple: no 0.05–0.09% premium and ~100k gas of flash plumbing. This is
 *     exactly how the 15.09 cascade winner 0xceE74050 ran (tx 0x944fcc13…: Morpho transfer
 *     first, swaps, USDC to Morpho last).
 *   - Swaps go straight into UniV3-style pools (pool.swap + callback) — Uniswap V3, Aerodrome
 *     SlipStream of ANY factory, PancakeSwap V3. v4 was pinned to the router of the OLD
 *     SlipStream factory 0x5e7BB104…; the deep cbXRP pools (cbXRP/WETH $1.1M 0xb90fe999…,
 *     cbXRP/cbBTC 0x62916b91…) live on the new factory 0xf8f2eb49… and were unreachable.
 *     Pool-direct also saves the router overhead on every hop.
 *   - `legs` = several independent routes, each a chain of hops. The winner of 15.09 split
 *     67.8k cbXRP into three routes; a single pool of any depth loses the size to slippage.
 *   - A hop may instead call an owner-whitelisted aggregator with calldata built off-chain
 *     (0x / Odos / KyberSwap) — its amountIn is baked into that calldata.
 *   - Precheck mirrors Morpho's own health math (interest accrued with borrowRateView), so a
 *     shot that lands a block early, or after a competitor took the position, returns for
 *     ~30–40k gas instead of reverting deep inside the swap path. It also warms the exact
 *     slots Morpho reads next, so on the happy path it costs little extra.
 *
 * Callback safety: both callbacks are only honoured inside our own liquidation — a transient
 * flag (onMorphoLiquidate) and a transient "expected pool" (swap callbacks). Nothing else can
 * pull tokens out of this contract.
 */

// ── Interfaces ────────────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

struct Market {
    uint128 totalSupplyAssets;
    uint128 totalSupplyShares;
    uint128 totalBorrowAssets;
    uint128 totalBorrowShares;
    uint128 lastUpdate;
    uint128 fee;
}

interface IMorpho {
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256, uint256);

    function position(bytes32 id, address user)
        external view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral);

    function market(bytes32 id)
        external view returns (
            uint128 totalSupplyAssets, uint128 totalSupplyShares,
            uint128 totalBorrowAssets, uint128 totalBorrowShares,
            uint128 lastUpdate, uint128 fee
        );
}

interface IIrm {
    function borrowRateView(MarketParams calldata marketParams, Market calldata market)
        external view returns (uint256);
}

interface IOracle {
    function price() external view returns (uint256);
}

interface IV3Pool {
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

// ── Main contract ─────────────────────────────────────────────────────────────

contract MorphoLiquidatorV5 {

    // ── Routing ───────────────────────────────────────────────────────────────

    uint8 public constant HOP_V3_POOL    = 0;  // target = UniV3-style pool, tokenIn→tokenOut
    uint8 public constant HOP_AGGREGATOR = 1;  // target = whitelisted router, data = calldata

    /// One swap step. tokenIn is implied: the collateral for the first hop of a leg, the
    /// previous hop's tokenOut after that.
    struct Hop {
        uint8   kind;
        address target;
        address tokenOut;
        bytes   data;       // HOP_AGGREGATOR only: the router calldata
    }

    /// One route. amountIn = collateral fed into its first hop; 0 = everything still unsold
    /// (use it on the last leg so rounding dust never stays behind).
    struct Leg {
        uint256 amountIn;
        Hop[]   hops;
    }

    // ── Precheck skip reasons (event + checkLiquidatable) ─────────────────────

    uint8 public constant OK             = 0;
    uint8 public constant SKIP_HEALTHY   = 1;  // price not applied yet / position recovered
    uint8 public constant SKIP_NO_DEBT   = 2;  // repaid or fully liquidated by someone else
    uint8 public constant SKIP_TOO_LARGE = 3;  // asked for more than is left (partial by someone else)
    uint8 public constant SKIP_EXPIRED   = 4;  // deadline passed

    // ── Morpho constants (morpho-blue src/libraries/ConstantsLib.sol) ─────────

    uint256 internal constant WAD = 1e18;
    uint256 internal constant ORACLE_PRICE_SCALE = 1e36;
    uint256 internal constant MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18;
    uint256 internal constant LIQUIDATION_CURSOR = 0.3e18;
    uint256 internal constant VIRTUAL_SHARES = 1e6;
    uint256 internal constant VIRTUAL_ASSETS = 1;

    // UniV3 TickMath bounds, +1/−1 = "no price limit".
    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    // Transient slots.
    bytes32 internal constant T_IN_LIQUIDATION = keccak256("v5.inLiquidation");
    bytes32 internal constant T_EXPECTED_POOL  = keccak256("v5.expectedPool");
    bytes32 internal constant T_MAX_PAY        = keccak256("v5.maxPay");

    // ── State ─────────────────────────────────────────────────────────────────

    IMorpho public immutable MORPHO;
    address public immutable owner;

    mapping(address => bool) public operators;
    mapping(address => bool) public swapTargets;   // aggregator routers allowed in HOP_AGGREGATOR

    // ── Events ────────────────────────────────────────────────────────────────

    event MorphoLiquidated(
        address indexed borrower,
        address indexed collateralToken,
        address indexed loanToken,
        uint256 seizedAssets,
        uint256 repaidAssets,
        uint256 profit
    );

    event MorphoSkipped(address indexed borrower, bytes32 indexed marketId, uint8 reason);

    // ── Errors ────────────────────────────────────────────────────────────────

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error TargetNotAllowed();
    error SwapFailed();
    error ProfitTooLow(uint256 got, uint256 need);
    error TokenCallFailed();

    constructor(address morpho) {
        MORPHO = IMorpho(morpho);
        owner = msg.sender;
        operators[msg.sender] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    // ── Admin ─────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner {
        operators[op] = allowed;
    }

    function setSwapTarget(address target, bool allowed) external onlyOwner {
        swapTargets[target] = allowed;
    }

    /// Standing max allowance of a loan token to Morpho. Safe: Morpho only ever pulls from
    /// msg.sender, and nothing but this contract's own liquidate() makes us its msg.sender.
    function approveMorpho(address token, bool on) external onlyOwner {
        _approve(token, address(MORPHO), on ? type(uint256).max : 0);
    }

    // amount == 0 → the whole balance
    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        _transfer(token, owner, (amount == 0 || amount > bal) ? bal : amount);
    }

    function withdrawETH() external onlyOwner {
        (bool ok,) = owner.call{value: address(this).balance}("");
        ok;
    }

    // ── Entry point ───────────────────────────────────────────────────────────

    /**
     * @param seizedAssets  collateral to seize (repaidShares must be 0), or 0 when
     * @param repaidShares  is used instead — Morpho requires exactly one of the two.
     * @param minProfit     loan-token units that must remain after paying Morpho back.
     * @param deadline      unix ts; 0 = none. Past it the shot returns (SKIP_EXPIRED).
     * @param legs          routes that sell the seized collateral into the loan token.
     */
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        uint256 minProfit,
        uint256 deadline,
        Leg[] calldata legs
    ) external {
        if (!operators[msg.sender]) revert NotOperator();

        bytes32 id = keccak256(abi.encode(marketParams));
        uint8 reason = (deadline != 0 && block.timestamp > deadline)
            ? SKIP_EXPIRED
            : _precheck(marketParams, id, borrower, seizedAssets, repaidShares);
        if (reason != OK) {
            emit MorphoSkipped(borrower, id, reason);
            return;
        }

        address loan = marketParams.loanToken;
        address coll = marketParams.collateralToken;
        uint256 loanBefore = IERC20(loan).balanceOf(address(this));

        _tstore(T_IN_LIQUIDATION, 1);
        (uint256 seized, uint256 repaid) = MORPHO.liquidate(
            marketParams, borrower, seizedAssets, repaidShares,
            abi.encode(loan, coll, loanBefore, minProfit, legs)
        );
        _tstore(T_IN_LIQUIDATION, 0);

        uint256 profit = IERC20(loan).balanceOf(address(this));
        if (profit > 0) _transfer(loan, owner, profit);
        uint256 leftover = IERC20(coll).balanceOf(address(this));
        if (leftover > 0) _transfer(coll, owner, leftover);

        emit MorphoLiquidated(borrower, coll, loan, seized, repaid, profit);
    }

    // ── Morpho callback ───────────────────────────────────────────────────────

    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_LIQUIDATION) != 1) revert BadCallback();

        (address loan, address coll, uint256 loanBefore, uint256 minProfit, Leg[] memory legs) =
            abi.decode(data, (address, address, uint256, uint256, Leg[]));

        uint256 n = legs.length;
        for (uint256 i = 0; i < n; ++i) {
            Leg memory leg = legs[i];
            uint256 amount = leg.amountIn;
            if (amount == 0) amount = IERC20(coll).balanceOf(address(this));
            address tokenIn = coll;
            uint256 m = leg.hops.length;
            for (uint256 j = 0; j < m; ++j) {
                Hop memory hop = leg.hops[j];
                amount = _swap(hop, tokenIn, amount);
                tokenIn = hop.tokenOut;
            }
            if (tokenIn != loan) revert BadHop();   // every leg must end in the loan token
        }

        uint256 got = IERC20(loan).balanceOf(address(this)) - loanBefore;
        uint256 need = repaidAssets + minProfit;
        if (got < need) revert ProfitTooLow(got, need);

        // Standing allowance (approveMorpho) spares a zero→nonzero allowance write per shot;
        // top it up here only if a loan token was never pre-approved.
        if (IERC20(loan).allowance(address(this), address(MORPHO)) < repaidAssets) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }
    }

    // ── Swaps ─────────────────────────────────────────────────────────────────

    function _swap(Hop memory hop, address tokenIn, uint256 amountIn) internal returns (uint256 out) {
        if (hop.kind == HOP_V3_POOL) {
            bool zeroForOne = tokenIn < hop.tokenOut;
            _tstore(T_EXPECTED_POOL, uint256(uint160(hop.target)));
            _tstore(T_MAX_PAY, amountIn);
            (int256 a0, int256 a1) = IV3Pool(hop.target).swap(
                address(this), zeroForOne, int256(amountIn),
                zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1,
                abi.encode(tokenIn)
            );
            _tstore(T_EXPECTED_POOL, 0);
            out = uint256(-(zeroForOne ? a1 : a0));
        } else if (hop.kind == HOP_AGGREGATOR) {
            if (!swapTargets[hop.target]) revert TargetNotAllowed();
            uint256 before = IERC20(hop.tokenOut).balanceOf(address(this));
            _approve(tokenIn, hop.target, amountIn);
            (bool ok,) = hop.target.call(hop.data);
            if (!ok) revert SwapFailed();
            _approve(tokenIn, hop.target, 0);
            out = IERC20(hop.tokenOut).balanceOf(address(this)) - before;
        } else {
            revert BadHop();
        }
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    // Aerodrome SlipStream pools call uniswapV3SwapCallback as well; PancakeSwap V3 renames it.
    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    // Flare (F10, 11.10.2026): Enosys DEX V3 is a UniV3 fork with the callback renamed; Algebra
    // Integral pools (factory 0x805488da) take the same swap(…) selector 0x128acb08, the same
    // sqrt-price bounds and pay through algebraSwapCallback with the same arguments.
    function enosysdexV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function algebraSwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function _payPool(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (msg.sender != address(uint160(_tload(T_EXPECTED_POOL)))) revert BadCallback();
        _tstore(T_EXPECTED_POOL, 0);   // one payment per swap
        uint256 pay = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        if (pay > _tload(T_MAX_PAY)) revert BadCallback();
        _transfer(abi.decode(data, (address)), msg.sender, pay);
    }

    // ── Precheck: Morpho's liquidatability, read-only ─────────────────────────

    /// Same verdict Morpho.liquidate would reach at this block, without touching state.
    function checkLiquidatable(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares
    ) external view returns (uint8) {
        return _precheck(marketParams, keccak256(abi.encode(marketParams)), borrower, seizedAssets, repaidShares);
    }

    function _precheck(
        MarketParams calldata mp,
        bytes32 id,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares
    ) internal view returns (uint8) {
        (, uint128 borrowShares, uint128 collateral) = MORPHO.position(id, borrower);
        if (borrowShares == 0) return SKIP_NO_DEBT;

        Market memory m;
        (m.totalSupplyAssets, m.totalSupplyShares, m.totalBorrowAssets,
         m.totalBorrowShares, m.lastUpdate, m.fee) = MORPHO.market(id);

        // Morpho._accrueInterest, borrow side only (the fee mints supply shares, not debt).
        uint256 totalBorrowAssets = m.totalBorrowAssets;
        uint256 elapsed = block.timestamp - m.lastUpdate;
        if (elapsed != 0 && mp.irm != address(0)) {
            uint256 rate = IIrm(mp.irm).borrowRateView(mp, m);
            totalBorrowAssets += _wMulDown(totalBorrowAssets, _wTaylorCompounded(rate, elapsed));
        }
        uint256 totalBorrowShares = m.totalBorrowShares;

        uint256 price = IOracle(mp.oracle).price();

        // Morpho._isHealthy
        uint256 borrowed = _mulDivUp(borrowShares, totalBorrowAssets + VIRTUAL_ASSETS, totalBorrowShares + VIRTUAL_SHARES);
        uint256 maxBorrow = _wMulDown(_mulDivDown(collateral, price, ORACLE_PRICE_SCALE), mp.lltv);
        if (maxBorrow >= borrowed) return SKIP_HEALTHY;

        // Morpho.liquidate would underflow position.borrowShares / position.collateral.
        if (seizedAssets > 0) {
            if (seizedAssets > collateral) return SKIP_TOO_LARGE;
            uint256 lif = _min(
                MAX_LIQUIDATION_INCENTIVE_FACTOR,
                _wDivDown(WAD, WAD - _wMulDown(LIQUIDATION_CURSOR, WAD - mp.lltv))
            );
            uint256 quoted = _mulDivUp(seizedAssets, price, ORACLE_PRICE_SCALE);
            repaidShares = _mulDivUp(
                _mulDivUp(quoted, WAD, lif),
                totalBorrowShares + VIRTUAL_SHARES, totalBorrowAssets + VIRTUAL_ASSETS
            );
        }
        if (repaidShares > borrowShares) return SKIP_TOO_LARGE;
        return OK;
    }

    // ── Math (morpho-blue MathLib) ────────────────────────────────────────────

    function _mulDivDown(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return (x * y) / d; }
    function _mulDivUp(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return (x * y + (d - 1)) / d; }
    function _wMulDown(uint256 x, uint256 y) internal pure returns (uint256) { return (x * y) / WAD; }
    function _wDivDown(uint256 x, uint256 y) internal pure returns (uint256) { return (x * WAD) / y; }
    function _min(uint256 a, uint256 b) internal pure returns (uint256) { return a < b ? a : b; }

    function _wTaylorCompounded(uint256 x, uint256 n) internal pure returns (uint256) {
        uint256 first = x * n;
        uint256 second = _mulDivDown(first, first, 2 * WAD);
        uint256 third = _mulDivDown(second, first, 3 * WAD);
        return first + second + third;
    }

    // ── Token helpers (tolerate tokens that return nothing) ───────────────────

    function _transfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.transfer, (to, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _approve(address token, address spender, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.approve, (spender, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    // ── Transient storage (EIP-1153, live on Base since Ecotone) ──────────────

    function _tstore(bytes32 slot, uint256 v) internal { assembly { tstore(slot, v) } }
    function _tload(bytes32 slot) internal view returns (uint256 v) { assembly { v := tload(slot) } }
}
