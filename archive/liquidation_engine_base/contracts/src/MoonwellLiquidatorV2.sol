// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MoonwellLiquidatorV2 (Base, Moonwell = Compound v2 fork)
 * @notice V1 (L1 of MW-L, docs/2026-10_MOONWELL/2026-10-12_MW0_MOONWELL_PLAN.md §5.0) + MW-GOV
 *         (docs/2026-10_MOONWELL/2026-10-17_MW_GOV.md): `liquidate` / `checkLiquidatable` are V1 byte for
 *         byte in behaviour, so the engine switches by address only. Direct liquidation only — no paid
 *         OEV path (updatePriceEarlyAndLiquidate), owner decision 13.10.
 *
 * MW-GOV (17.10.2026, block 52 735 935): a bot executed a queued Moonwell proposal
 * (TemporalGovernor.executeProposal(VAA) — permissionless once queueTime + proposalDelay has passed;
 * 5× _setCollateralFactor) and liquidated in the SAME tx: positions healthy one block earlier, no price
 * move, nothing for a price/interest trigger to see. The proposal and its signed VAA are on-chain a day
 * ahead (queueProposal). `executeAndLiquidate` does the same: try executeProposal (already executed or
 * not yet executable → go on: a plain backrun of whoever executed), then every shot in its own self-call
 * (one taken / healthy / reverting borrower does not undo the others). `simulateAfterProposal` is the
 * eth_call twin: the exact post-proposal verdict + size for each candidate at the ETA timestamp.
 *
 * Flow (one tx, one external entry point):
 *   precheck + sizing (accrues both markets, then views) ── nothing to take → emit Skipped, return
 *   └─ MORPHO.flashLoan(loanUnderlying, repay, data)              (Morpho Blue flash, 0% fee)
 *        └─ onMorphoFlashLoan: mLoan.liquidateBorrow(borrower, repay, mColl)   error code ≠ 0 → revert
 *                              mColl.redeem(all seized mTokens)                  error code ≠ 0 → revert
 *                              mWETH pays raw ETH (MWethDelegate → WethUnwrapper) → WETH.deposit
 *                              sell collateral underlying along `legs` (v5 swap code, verbatim)
 *                              balance ≥ flash + minProfit, else ProfitTooLow
 *        Morpho pulls `repay` of the loan token back after the callback.
 *   └─ sweep the profit (loan token) and any unsold collateral to the owner.
 *
 * Why the precheck accrues (MW-R7): MToken.liquidateBorrowInternal accrues the borrowed AND the
 * collateral market, then Comptroller.liquidateBorrowAllowed reads getAccountLiquidityInternal
 * (stored balances of every other market). Calling accrueInterest() on the same two markets first
 * makes getAccountLiquidity() return exactly the verdict liquidateBorrow will reach — including the
 * "crossed by interest only" class — and the second accrue inside liquidateBorrow is a no-op.
 *
 * Why sizing is clamped on-chain: the borrow grows every second and competitors take partial
 * bites, so the off-chain size is a ceiling, not a promise. repay is cut to (a) close factor ×
 * borrowBalance, (b) what the borrower's collateral can pay for (else LIQUIDATE_SEIZE_TOO_MUCH
 * reverts deep inside), (c) the collateral market's cash (else redeem fails with
 * TOKEN_INSUFFICIENT_CASH — mUSDC sat at 0 cash for weeks, MW-R1).
 *
 * Compound v2 returns error codes instead of reverting (MW-R7): a "successful" liquidateBorrow
 * that returned 3 liquidated nothing. Every code is checked.
 *
 * Callback safety: onMorphoFlashLoan only inside our own liquidate() (transient flag), swap
 * callbacks only from the pool we are calling (transient expected pool), as in v5.
 */

// ── Interfaces ────────────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

interface IWETH {
    function deposit() external payable;
}

interface IMorphoFlash {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface IComptroller {
    function getAccountLiquidity(address account) external view returns (uint256, uint256, uint256);
    function liquidateCalculateSeizeTokens(address mBorrowed, address mCollateral, uint256 repay)
        external view returns (uint256, uint256);
    function closeFactorMantissa() external view returns (uint256);
    function seizeGuardianPaused() external view returns (bool);
}

interface IMToken {
    function underlying() external view returns (address);
    function accrueInterest() external returns (uint256);
    function borrowBalanceStored(address account) external view returns (uint256);
    function balanceOf(address account) external view returns (uint256);
    function exchangeRateStored() external view returns (uint256);
    function getCash() external view returns (uint256);
    function protocolSeizeShareMantissa() external view returns (uint256);
    function liquidateBorrow(address borrower, uint256 repayAmount, address mTokenCollateral) external returns (uint256);
    function redeem(uint256 redeemTokens) external returns (uint256);
}

interface ITemporalGovernor {
    function executeProposal(bytes memory VAA) external;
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

contract MoonwellLiquidatorV2 {

    // ── Routing (same encoding as MorphoLiquidatorV5) ─────────────────────────

    uint8 public constant HOP_V3_POOL    = 0;  // target = UniV3-style pool, tokenIn→tokenOut
    uint8 public constant HOP_AGGREGATOR = 1;  // target = whitelisted router, data = calldata

    struct Hop {
        uint8   kind;
        address target;
        address tokenOut;
        bytes   data;       // HOP_AGGREGATOR only: the router calldata
    }

    /// amountIn = collateral underlying fed into the first hop; 0 = everything still unsold.
    /// No legs at all = collateral and loan underlying are the same token (e.g. WETH/WETH).
    struct Leg {
        uint256 amountIn;
        Hop[]   hops;
    }

    // ── Precheck skip reasons (event + checkLiquidatable) ─────────────────────

    uint8 public constant OK                = 0;
    uint8 public constant SKIP_HEALTHY      = 1;  // shortfall 0: price not applied yet / recovered / taken
    uint8 public constant SKIP_NO_DEBT      = 2;  // no borrow left in mLoan
    uint8 public constant SKIP_NO_COLLATERAL= 3;  // no mColl balance to seize
    uint8 public constant SKIP_EXPIRED      = 4;  // deadline passed
    uint8 public constant SKIP_NO_CASH      = 5;  // collateral market cannot pay out even 1 unit
    uint8 public constant SKIP_PAUSED       = 6;  // seizeGuardianPaused — seize would revert
    uint8 public constant SKIP_COMPTROLLER  = 7;  // accrue / liquidity / seize-calc returned an error code

    uint256 internal constant EXP = 1e18;

    // UniV3 TickMath bounds, +1/−1 = "no price limit".
    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    // Transient slots.
    bytes32 internal constant T_IN_FLASH      = keccak256("mw1.inFlash");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("mw1.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("mw1.maxPay");
    bytes32 internal constant T_SEIZED        = keccak256("mw1.seized");     // callback → event
    bytes32 internal constant T_REDEEMED      = keccak256("mw1.redeemed");

    // ── State ─────────────────────────────────────────────────────────────────

    IMorphoFlash public immutable MORPHO;
    /// Moonwell TemporalGovernor (admin of the Comptroller). Immutable and called with one fixed selector:
    /// an operator key cannot make this contract call anything else.
    address public immutable GOVERNOR;
    IComptroller public immutable COMPTROLLER;
    address public immutable WETH;
    address public immutable owner;

    mapping(address => bool) public operators;
    mapping(address => bool) public swapTargets;   // aggregator routers allowed in HOP_AGGREGATOR

    // ── Events ────────────────────────────────────────────────────────────────

    event MoonwellLiquidated(
        address indexed borrower,
        address indexed mLoan,
        address indexed mColl,
        uint256 repaid,          // loan underlying
        uint256 seizedTokens,    // mColl received by us (after the 3% protocol share)
        uint256 redeemed,        // collateral underlying out of redeem
        uint256 profit           // loan underlying swept to the owner
    );

    event MoonwellSkipped(address indexed borrower, address indexed mLoan, address indexed mColl, uint8 reason);

    /// executed = our executeProposal call succeeded (false: already executed by someone / not yet / paused).
    event GovernanceExecuted(bytes32 indexed vaaHash, bool executed);
    /// A shot of executeAndLiquidate reverted (route, profit, liquidation error) — the others still run.
    event ShotFailed(address indexed borrower, address indexed mLoan, address indexed mColl, bytes reason);

    // ── Errors ────────────────────────────────────────────────────────────────

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error TargetNotAllowed();
    error SwapFailed();
    error LiquidateFailed(uint256 code);
    error RedeemFailed(uint256 code);
    error ProfitTooLow(uint256 got, uint256 need);
    error TokenCallFailed();
    error NotSelf();

    constructor(address morpho, address comptroller, address weth, address governor) {
        MORPHO = IMorphoFlash(morpho);
        GOVERNOR = governor;
        COMPTROLLER = IComptroller(comptroller);
        WETH = weth;
        owner = msg.sender;
        operators[msg.sender] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// mWETH redeem pays raw ETH through WethUnwrapper; wrapped right after redeem.
    receive() external payable {}

    // ── Admin ─────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner {
        operators[op] = allowed;
    }

    function setSwapTarget(address target, bool allowed) external onlyOwner {
        swapTargets[target] = allowed;
    }

    /// Standing max allowance of a loan underlying to Morpho (flash repayment) or to an mToken
    /// (liquidateBorrow repayment). Safe: both only pull from msg.sender, and nothing but this
    /// contract's own liquidate() makes us their msg.sender.
    function approveSpender(address token, address spender, bool on) external onlyOwner {
        _approve(token, spender, on ? type(uint256).max : 0);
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
     * @param repayAmount  ceiling in loan underlying; 0 = close factor × current borrow. Clamped
     *                     on-chain by close factor, the borrower's collateral and the cash.
     * @param minProfit    loan-underlying units that must remain after the flash is repaid.
     * @param deadline     unix ts; 0 = none. Past it the shot returns (SKIP_EXPIRED).
     * @param legs         routes selling the collateral underlying into the loan underlying.
     */
    function liquidate(
        address mLoan,
        address mColl,
        address borrower,
        uint256 repayAmount,
        uint256 minProfit,
        uint256 deadline,
        Leg[] calldata legs
    ) external {
        if (!operators[msg.sender]) revert NotOperator();
        _liquidate(mLoan, mColl, borrower, repayAmount, minProfit, deadline, legs);
    }

    // ── MW-GOV: governance execution + liquidations in one tx ─────────────────

    struct Shot {
        address mLoan;
        address mColl;
        address borrower;
        uint256 repayAmount;   // ceiling, as in liquidate (clamped on-chain)
        uint256 minProfit;
        Leg[]   legs;
    }

    struct Check {
        address mLoan;
        address mColl;
        address borrower;
        uint256 repayAmount;
    }

    /**
     * @param vaa       signed Wormhole VAA of a queued proposal; empty = no execution (batch backrun).
     * @param deadline  unix ts; 0 = none. Past it nothing is executed or liquidated.
     * @param shots     liquidations after the proposal, each in its own self-call (try/catch).
     */
    function executeAndLiquidate(bytes calldata vaa, uint256 deadline, Shot[] calldata shots) external {
        if (!operators[msg.sender]) revert NotOperator();
        if (deadline != 0 && block.timestamp > deadline) {
            for (uint256 i = 0; i < shots.length; ++i) {
                emit MoonwellSkipped(shots[i].borrower, shots[i].mLoan, shots[i].mColl, SKIP_EXPIRED);
            }
            return;
        }
        if (vaa.length != 0) _executeProposal(vaa);
        for (uint256 i = 0; i < shots.length; ++i) {
            try this.liquidateShot(shots[i]) {
            } catch (bytes memory err) {
                emit ShotFailed(shots[i].borrower, shots[i].mLoan, shots[i].mColl, err);
            }
        }
    }

    /// Self-call target of executeAndLiquidate: a revert here is caught there, per shot.
    function liquidateShot(Shot calldata s) external {
        if (msg.sender != address(this)) revert NotSelf();
        _liquidate(s.mLoan, s.mColl, s.borrower, s.repayAmount, s.minProfit, 0, s.legs);
    }

    /// eth_call (blockOverrides.time = ETA): execute the proposal, then the V1 precheck + clamped size of
    /// every candidate on the post-proposal state. executed = false → verdicts are on the current state.
    function simulateAfterProposal(bytes calldata vaa, Check[] calldata checks)
        external returns (bool executed, uint8[] memory reasons, uint256[] memory repays,
                          uint256[] memory seizes, uint256[] memory redeems)
    {
        if (vaa.length != 0) executed = _executeProposal(vaa);
        uint256 n = checks.length;
        reasons = new uint8[](n);
        repays = new uint256[](n);
        seizes = new uint256[](n);
        redeems = new uint256[](n);
        for (uint256 i = 0; i < n; ++i) {
            Check calldata c = checks[i];
            (reasons[i], repays[i], seizes[i], redeems[i]) = _size(c.mLoan, c.mColl, c.borrower, c.repayAmount);
        }
    }

    function _executeProposal(bytes calldata vaa) internal returns (bool ok) {
        (ok,) = GOVERNOR.call(abi.encodeCall(ITemporalGovernor.executeProposal, (vaa)));
        emit GovernanceExecuted(keccak256(vaa), ok);
    }

    function _liquidate(
        address mLoan,
        address mColl,
        address borrower,
        uint256 repayAmount,
        uint256 minProfit,
        uint256 deadline,
        Leg[] calldata legs
    ) internal {
        uint8 reason;
        uint256 repay;
        if (deadline != 0 && block.timestamp > deadline) {
            reason = SKIP_EXPIRED;
        } else {
            (reason, repay,,) = _size(mLoan, mColl, borrower, repayAmount);
        }
        if (reason != OK) {
            emit MoonwellSkipped(borrower, mLoan, mColl, reason);
            return;
        }

        address loan = IMToken(mLoan).underlying();
        address coll = IMToken(mColl).underlying();
        uint256 loanBefore = IERC20(loan).balanceOf(address(this));

        _tstore(T_IN_FLASH, 1);
        MORPHO.flashLoan(loan, repay, abi.encode(mLoan, mColl, borrower, loan, coll, loanBefore, minProfit, legs));
        _tstore(T_IN_FLASH, 0);

        uint256 profit = IERC20(loan).balanceOf(address(this));
        if (profit > 0) _transfer(loan, owner, profit);
        if (coll != loan) {
            uint256 leftover = IERC20(coll).balanceOf(address(this));
            if (leftover > 0) _transfer(coll, owner, leftover);
        }

        emit MoonwellLiquidated(borrower, mLoan, mColl, repay, _tload(T_SEIZED), _tload(T_REDEEMED), profit);
    }

    // ── Morpho flash callback ─────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_FLASH) != 1) revert BadCallback();
        _tstore(T_IN_FLASH, 2);   // one callback per shot

        (address mLoan, address mColl, address borrower, address loan, address coll,
         uint256 loanBefore, uint256 minProfit, Leg[] memory legs) =
            abi.decode(data, (address, address, address, address, address, uint256, uint256, Leg[]));

        // 1. repay the borrow, receive mColl
        if (IERC20(loan).allowance(address(this), mLoan) < assets) _approve(loan, mLoan, type(uint256).max);
        uint256 mBefore = IMToken(mColl).balanceOf(address(this));
        uint256 code = IMToken(mLoan).liquidateBorrow(borrower, assets, mColl);
        if (code != 0) revert LiquidateFailed(code);
        uint256 seized = IMToken(mColl).balanceOf(address(this)) - mBefore;

        // 2. redeem everything seized into the collateral underlying
        uint256 collBefore = IERC20(coll).balanceOf(address(this));
        code = IMToken(mColl).redeem(seized);
        if (code != 0) revert RedeemFailed(code);
        if (coll == WETH && address(this).balance > 0) IWETH(WETH).deposit{value: address(this).balance}();
        uint256 redeemed = IERC20(coll).balanceOf(address(this)) - collBefore;
        _tstore(T_SEIZED, seized);
        _tstore(T_REDEEMED, redeemed);

        // 3. sell into the loan underlying (v5 swap code)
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

        // 4. flash + profit must be there; loanBefore + assets was the balance right after the flash
        //    arrived, `assets` of it went into liquidateBorrow.
        uint256 have = IERC20(loan).balanceOf(address(this));
        uint256 need = loanBefore + assets + minProfit;
        if (have < need) revert ProfitTooLow(have > loanBefore ? have - loanBefore : 0, assets + minProfit);

        if (IERC20(loan).allowance(address(this), address(MORPHO)) < assets) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }
    }

    // ── Precheck + sizing ─────────────────────────────────────────────────────

    /// Same verdict liquidateBorrow + redeem would reach in this block, plus the clamped size.
    /// Not a view (accrues the two markets): call it with eth_call.
    function checkLiquidatable(address mLoan, address mColl, address borrower, uint256 repayAmount)
        external returns (uint8 reason, uint256 repay, uint256 seizeTokens, uint256 redeemAmount)
    {
        return _size(mLoan, mColl, borrower, repayAmount);
    }

    function _size(address mLoan, address mColl, address borrower, uint256 repayAmount)
        internal returns (uint8, uint256, uint256, uint256)
    {
        if (COMPTROLLER.seizeGuardianPaused()) return (SKIP_PAUSED, 0, 0, 0);
        if (IMToken(mLoan).accrueInterest() != 0) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (mColl != mLoan && IMToken(mColl).accrueInterest() != 0) return (SKIP_COMPTROLLER, 0, 0, 0);

        (uint256 err,, uint256 shortfall) = COMPTROLLER.getAccountLiquidity(borrower);
        if (err != 0) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (shortfall == 0) return (SKIP_HEALTHY, 0, 0, 0);

        // (a) close factor — Comptroller: repay > mul_ScalarTruncate(closeFactor, borrowBalanceStored) → TOO_MUCH_REPAY
        uint256 maxClose = COMPTROLLER.closeFactorMantissa() * IMToken(mLoan).borrowBalanceStored(borrower) / EXP;
        uint256 repay = (repayAmount == 0 || repayAmount > maxClose) ? maxClose : repayAmount;
        if (repay == 0) return (SKIP_NO_DEBT, 0, 0, 0);

        // (b) collateral — seizeTokens > balanceOf(borrower) → LIQUIDATE_SEIZE_TOO_MUCH revert
        uint256 bal = IMToken(mColl).balanceOf(borrower);
        if (bal == 0) return (SKIP_NO_COLLATERAL, 0, 0, 0);
        (bool ok, uint256 seize, uint256 redeemAmt) = _quote(mLoan, mColl, repay);
        if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (seize > bal) {
            // seize is linear in repay with a floor; repay·bal/(seize+1) keeps it strictly under bal
            repay = repay * bal / (seize + 1);
            if (repay == 0) return (SKIP_NO_COLLATERAL, 0, 0, 0);
            (ok, seize, redeemAmt) = _quote(mLoan, mColl, repay);
            if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
        }

        // (c) cash — redeemFresh: getCashPrior() < redeemAmount → TOKEN_INSUFFICIENT_CASH.
        //     Same market: our repay lands in the cash before the redeem.
        uint256 cash = IMToken(mColl).getCash() + (mColl == mLoan ? repay : 0);
        if (redeemAmt > cash) {
            if (mColl == mLoan || cash == 0) return (SKIP_NO_CASH, 0, 0, 0);
            repay = repay * cash / (redeemAmt + 1);
            if (repay == 0) return (SKIP_NO_CASH, 0, 0, 0);
            (ok, seize, redeemAmt) = _quote(mLoan, mColl, repay);
            if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
            if (redeemAmt > cash) return (SKIP_NO_CASH, 0, 0, 0);
        }
        return (OK, repay, seize, redeemAmt);
    }

    /// seizeTokens (total) and the underlying our share redeems to — MToken.seizeInternal math:
    /// protocolSeizeTokens = mul_(seize, protocolSeizeShare); ours = seize − that;
    /// redeemAmount = mul_ScalarTruncate(exchangeRateStored, ours).
    function _quote(address mLoan, address mColl, uint256 repay) internal view returns (bool, uint256, uint256) {
        (uint256 err, uint256 seize) = COMPTROLLER.liquidateCalculateSeizeTokens(mLoan, mColl, repay);
        if (err != 0) return (false, 0, 0);
        uint256 ours = seize - seize * IMToken(mColl).protocolSeizeShareMantissa() / EXP;
        return (true, seize, IMToken(mColl).exchangeRateStored() * ours / EXP);
    }

    // ── Swaps (MorphoLiquidatorV5, verbatim) ──────────────────────────────────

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

    function _payPool(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (msg.sender != address(uint160(_tload(T_EXPECTED_POOL)))) revert BadCallback();
        _tstore(T_EXPECTED_POOL, 0);   // one payment per swap
        uint256 pay = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        if (pay > _tload(T_MAX_PAY)) revert BadCallback();
        _transfer(abi.decode(data, (address)), msg.sender, pay);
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
